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

**Layers & Volumes panel** (right):
- **Layers** at the top lists what the map shows: the surface (with its symbology), volumes, contours, exclusion areas (each area below it), checkpoints and the measurement.
  - **Ticks:** each layer's tick shows or hides it. For an exclusion area, the tick turns it on or off (volumes are recomputed).
  - **Right-click** for its options: symbology, contour settings, export, rename, zoom to…
  - **+** adds contours, an exclusion area, a measurement or checkpoints.
  - **−** (or **Delete**) removes the selected contours, exclusion area or measurement.
- **Volumes** below: the site, the volume list and its buttons (New Volume, Settings, Delete, Compute, Compute All).

**Results panel** (right, under Layers & Volumes): the selected volume's results (or the total of several selected), any warnings, and the surface's details. Drag the divider between the two panels to give either more room.

VolCalc opens on the **Home** tab. It has:
- **New Project…**, **Open Project…** and **Open Point Cloud / DEM…**;
- your **recent projects**: double-click one to open it, or right-click to show it in its folder, copy its path or remove it from the list;
- the **user guide (PDF)** and the **changelog**, with what's new in this version.

Opening anything switches to the map. Come back with the **Home** tab or **View ▸ Home** (`Ctrl+Shift+H`). The **Help** menu also opens the user guide (`F1`) and the changelog.

**The window:** the toolbar across the top has the main tools (Open, Save, New Volume, Exclusion, Measure, Cross-Section, Compute, Compute All, Accuracy, Report; hover for the shortcut, **View ▸ Toolbar** hides it). The map and 3D view are in the middle. On the right, **Layers & Volumes** holds the layers, the site and the volume list, and **Results** under it shows the selected volume's results and the surface details. Both panels step aside on the Home tab. The map has a light frame around the surface to match the window; **View ▸ Dark Map Background** gives the dark frame (also behind cross-section profiles).

1. **File ▸ Open Point Cloud / DEM…** (`Ctrl+Shift+O`; `.las`, `.laz`, `.tif`). For point clouds you choose grid cell size, cell statistic and class filter. Noise classes 7 and 18 are excluded by default.
   **Map symbology** (in the map toolbar, saved with the project): **Hillshade**, **Hillshade (colour)**, **Elevation**, **Intensity** or **RGB (true colour)**. Elevation and intensity have a palette and a legend with the value range; **Relief** shades elevation, intensity or RGB with the hillshade. Intensity and RGB need a point cloud with those values; otherwise they are greyed out. The status bar also shows the intensity or RGB under the cursor. *View ▸ Colour hillshade* switches the map to the colour hillshade.
2. **New Volume** (`N`). Click vertices on the map. To finish, double-click, right-click or press **Enter**. **Backspace** undoes the last vertex and **Esc** cancels.
   The volume computes as soon as the polygon closes.
3. **Settings…** (`Ctrl+E` or double-click a volume) opens the Volume Settings dialog:
   - **Base Surface**: Triangulated (Default), Fit Plane, Align with Average / Lowest / Highest point, Custom Altitude, each with a line saying when to use it.
   - **Display**: vertex/line colour and size, base and terrain colour and shader. Terrain above the base shows in the terrain colour (red), and the base, where it sits above the terrain, shows in the base colour (green).
   - **Advanced**: densified-perimeter base, vertex-Z search radius, polygon-Z vertices, void filling, σz uncertainty, vertical-unit override.
4. **Edit a perimeter** (selected volume, 2D map):
   - drag a vertex to move it
   - drag the hollow handle in the middle of an edge, or double-click the edge, to insert a vertex
   - right-click a vertex (or Ctrl+click it) to delete it

   The volume recomputes when you release. **Edit ▸ Undo / Redo** (`Ctrl+Z` / `Ctrl+Y`) covers every change to volumes: drawing, vertex edits, renames, settings, visibility, duplicate, delete and import. While drawing, `Ctrl+Z` removes the last point.
5. The **3D View** tab shows the point cloud (or DEM) with the cut/fill surfaces.
   - You can draw volumes there too. Click **Draw Volume** (or **New Volume** while on the 3D tab), then click points on the surface. Double-click, right-click or press Enter to finish. Dragging still rotates the view.
   - **Display options** (second toolbar row, saved with the project):
     - **Points** on/off, **Size** 1–12 px (changes instantly), **Round** for round points instead of squares.
     - **Colour**: Automatic (RGB if the cloud has it, otherwise intensity), RGB, Intensity, Elevation, Classification (ASPRS colours) or a single colour (pick it with the swatch).
     - **Palette** for intensity and elevation: viridis, cividis, plasma, inferno, magma, turbo, terrain, gist earth, greys, and others.
     - **Surface**: drape the 2D map's **hillshade** (follows *View ▸ Colour hillshade*), an **elevation**-coloured DEM, the **intensity** raster or the **RGB** colours over the terrain mesh. Automatic shows the hillshade for DEMs and nothing under a point cloud. Untick **Points** to see only the surface.
     - **Checkpoints** (and **Labels**): the accuracy assessment's surveyed points at their surveyed XYZ. Checkpoints are cones whose tip is the surveyed point, coloured by |Δz| as on the 2D map; control points are grey cubes. Labels give the name and Δz.
     - Options that need data the surface doesn't have (RGB, intensity, classes) are greyed out with a tooltip explaining why.
   - The camera always stays upright. **Lock tilt** (on by default) holds the viewing angle, so dragging only spins around the scene. Set the angle in the **Tilt** box, use **Top** for a straight-down view, or untick the box to tilt freely.
6. **Volume ▸ Compare all base methods** shows a table of the net volume for every base method, with both vertex and densified perimeters.
7. **File ▸ Create PDF Report** (`Ctrl+P`): a site report with the title, site, client, survey date, who prepared it, an optional logo and notes. It contains:
   - a volume summary table with totals and an overview map (labels are placed so they don't overlap, with leader lines and a smaller font where piles are crowded)
   - optionally, a page per volume with a cut/fill map, a 3D view, the results and the diagnostics
   - a short method statement

   The report details are saved with the project, and "prepared by", organization and logo carry over to new projects.
8. **File ▸ Export ▸ Perimeters & Contours** (`Ctrl+Shift+E`):
   - **DXF** for CAD: 3D perimeters draped on the terrain, labels with volumes, and contours at their elevation (index contours on their own layer)
   - **KML** for Google Earth, with volumes in each balloon
   - **Shapefile**, **GeoPackage** or **GeoJSON**: polygons with volume attributes and, optionally, contours at the interval you choose

   The other items in **File ▸ Export** write the results CSV, GeoJSON with settings (re-importable), a JSON report, a cut/fill GeoTIFF and contours only.
9. **Rename** a volume by pressing `F2`, clicking the name of the selected volume, using the right-click menu, or editing the **Name** field in Settings. Names are kept unique automatically. The right-click menu also has Settings, Compute, Zoom to, Duplicate (`Ctrl+D`) and Delete.
10. **Select several volumes** with `Ctrl`+click, `Shift`+click or `Ctrl+A`. The results panel then shows their combined net volume, and Delete, Compute and Zoom act on all of them (one undo step for a multiple delete). Right-click ▸ **Export selected**, or **Volume ▸ Export Selected Volumes**, writes a PDF report, CSV, GeoJSON, JSON or DXF/KML/SHP/GPKG for just those volumes.

### Measure, contours and exclusion areas

- **Measure** (**Tools ▸ Measure**, `M`) opens a panel with three tools. The numbers update as you move the mouse, and **Copy** copies them as text.
  - **Distance:** click points along a path, then double-click, right-click or press Enter. It gives:
    - horizontal length and length along the ground (3D);
    - slope distance and height difference (Δz) between the ends;
    - grade (% and degrees) and min/max elevation;
    - per segment: length, Δz, grade and grid azimuth.
  - **Area:** gives the 2D area (also in acres or hectares), the surface (3D) area, the perimeter and the min/mean/max elevation.
  - **Point:** gives spot elevations, with the distance and Δz between consecutive points.
  - The tool stays on for the next measurement. **Esc** drops the one in progress, and a second **Esc** leaves the tool.
  - If heights and horizontal distances are in different units, 3D lengths and areas convert the heights first.
- **Contours** (**View ▸ Contours**, `Ctrl+Shift+C`; set up in **Tools ▸ Contours…**): contour lines over the whole surface, drawn on the map.
  - **Interval:** automatic (a round value giving about 25 contours) or your own.
  - **Index contours:** every Nth line (default 5) is drawn thicker and labelled, with labels re-placed as you zoom.
  - **Base elevation** and **Smoothing** (none, light, medium, strong): smoothing removes LiDAR noise from the lines but doesn't change volumes.
  - **Export…** (or **File ▸ Export ▸ Contours Only…**) writes DXF, GeoPackage, Shapefile or GeoJSON. The DXF has polylines at their elevations on layers `C-TOPO-MINR` and `C-TOPO-MAJR`, plus labels on `C-TOPO-TEXT`. GIS files get `elev` and `type` fields.
  - The PDF report can draw the contours on its maps (**Contours on the maps** in the report dialog). The settings are saved with the project.
  - **In the Layers list:** contours appear as their own layer. Untick to hide them, double-click for the settings, or **−** / right-click ▸ **Remove contours** to take them off the map and the list.
  - **Drawing speed:** on the map, only the contours in view are drawn, simplified to the screen's resolution. Zoomed out, the smallest loops are left out (index contours first) until you zoom in, so rough surfaces with tens of thousands of contour loops still pan and zoom smoothly. Exports always contain every line at full detail.
- **Exclusion areas** (**Tools ▸ Exclusion Areas**) remove things that aren't ground (a loader on a pile, a truck, a conveyor or people) from the surface.
  - **Drawing one:** **Draw Exclusion Area** (`X`): click around the object, a little outside it, then double-click to finish.
  - **What it does:** inside the area, the surface is removed and interpolated linearly from the ground around it, the same way data gaps are filled. Volumes that touch it are recomputed. 3D points inside it are hidden, and contours and measurements follow the corrected surface.
  - **Editing the outline:** double-click inside an area (or right-click it ▸ **Edit outline**, also in the Layers panel). Purple handles appear: drag a vertex to move it, drag a hollow handle (or double-click an edge) to add one, right-click or Ctrl+click a vertex to delete it. Press Esc or Enter, or click outside the area, when done. Each change recomputes the volumes it touches and is one undo step.
  - **On the map:** areas are hatched in purple. Right-click one to turn it off (its outline stays), edit its outline, rename it or delete it. The menu also lists them with on/off ticks, imports polygons (GeoJSON, SHP, GPKG, CSV) and removes them all. **Ctrl+Z** undoes any change.
  - **In results:** each volume shows how much of its area was excluded (**Excluded areas**: results, report, CSV and JSON), with a warning above 25%.
  - **Saving:** areas belong to the site and are saved with the project. The processed-surface cache keeps the surface as loaded, so areas can be changed at any time.
  - **Command line:** `volcalc compute … --exclude areas.geojson`. `volcalc report` applies each site's saved areas.

### Tonnage, uncertainty and cross-sections

- **Tonnage** (**Volume ▸ Material & Density…**, `Ctrl+M`, or right-click the volume list; also the **Material** tab of Volume Settings): pick a material preset (sand, gravel, crushed stone, topsoil, road salt, asphalt millings, coal, compost, mulch, wood chips…) or type one, and enter the bulk density in t/m³, US ton/yd³, lb/ft³ or kg/m³. Tonnage = net volume × density, shown in tonnes or US tons (**View ▸ Mass Unit**) in the results, the selection total, the report and the exports. Presets are typical loose densities; a measured density is better.
- **Volume uncertainty:** every volume gets a ± (1σ and 95 %) from the site's vertical accuracy, the RMSEV of the open-terrain checkpoints in the **Accuracy Assessment** (or a σz set per volume in Volume Settings ▸ Advanced).
  - **Surface term** = σz × area (the whole surface off by σz; a conservative upper bound).
  - **Base-fit term** = perimeter misfit RMSE × area, for Triangulated and Fit Plane bases.
  - Total = √(surface² + base²); a site total adds the surface terms (one shared σz) and combines the base terms in quadrature. It updates as checkpoints are marked.
- **Cross-sections** (**Tools ▸ Cross-Sections**, `Ctrl+Shift+X`; draw with **Tools ▸ Draw Cross-Section**, `S`): click points along a line on the map and double-click. The panel under the map shows the profile of the surface and the base of every volume the line crosses, with cut and fill shaded, and the cross-sectional cut and fill areas.
  - Hover over the profile to read chainage, elevation and cut/fill depth; a dot follows on the map.
  - Vertical exaggeration: fit, or a fixed ratio. Export the profile as CSV or PNG.
  - Sections are named A–A′, B–B′…, can be renamed or deleted (panel or Layers list), are saved per site and follow undo. The PDF report's **Cross-sections** option adds a map of the lines and every profile.
- **Command line:** `volcalc compute … --density 1.4ton/yd3 --material Gravel --sigma-z 0.03`; `volcalc profile site.tif --line "x1,y1 x2,y2" --polygons piles.geojson --out-csv a.csv --out-png a.png`. `volcalc report` uses each site's saved densities, checkpoints and sections.

### Accuracy assessment (GCPs / checkpoints)

**Tools ▸ Accuracy Assessment** (`Ctrl+Shift+A`) tests the active site's surface against surveyed points, vertically and horizontally, following the ASPRS Positional Accuracy Standards for Digital Geospatial Data, Edition 2, Version 2 (2024).

1. **Load points.** Use a CSV/TXT in P,N,E,Z,D order (the usual survey export) or P,E,N,Z,D; a header row is recognised. Without a header, VolCalc picks the order that puts the points on the surface. Choose whether the file's points are checkpoints, control points (GCPs) or decided by their description. With points already loaded you can **add** another file's points (e.g. GCPs to checkpoints) instead of replacing them.
   - **Coordinate systems:** set the points' **horizontal** system (EPSG code, e.g. `6589`, or `6318` for NAD83(2011) lat/long) and **vertical** datum: same as the surface, **ellipsoidal heights** (GNSS), or NAVD88 / NGVD29 / CGVD2013 / EGM2008 or any vertical EPSG code. If the surface file doesn't carry a vertical datum, set it under **Surface ▸ Vertical** (saved per site).
   - **Geoid models:** ellipsoidal heights ↔ NAVD88 needs a geoid grid (e.g. `us_noaa_g2018u0.tif`, GEOID18). VolCalc never falls back to a conversion without the geoid on its own: **Download geoid model** fetches it from cdn.proj.org once, or **Add grid file…** uses a copy you have. The preview shows the median surface-minus-point difference, which flags a wrong datum.
   - The conversion used is listed in the summary, CSV and PDF report.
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

Checkpoints are drawn in the 3D view too (cones at their surveyed elevation; **Checkpoints** in the 3D toolbar). On the map they are triangles coloured by |Δz| (control points as grey squares; **Tools ▸ Show Checkpoints on Map**). Points, marks and settings are saved per site in the project. Point clouds now also grid their **LiDAR intensity**, which is kept in the processed-surface cache. Caches saved by earlier versions have no intensity (and caches from before 0.6 have no per-point intensity or class for the 3D colour options): delete the project's `.vccache` file, and the point cloud is reprocessed (with intensity) the next time you open the project; saving rebuilds the cache. Loading a new surface for a site clears its target marks, since they were measured on the old surface.

Command line: `volcalc accuracy site.laz points.csv --horizontal intensity --control GCP3,GCP7 --survey-rmse-v 0.01 --target-v 0.05 --out-csv residuals.csv --out-pdf accuracy.pdf`. GNSS points in lat/long with ellipsoidal heights: `--points-crs EPSG:6318 --points-vcrs ellipsoid --surface-vcrs EPSG:5703` (add `--download-geoid` the first time); `--gcps gcps.csv` adds a file of control points. Without `--horizontal` it tests elevations only; `--horizontal ortho --ortho ortho.tif` finds targets in an orthophoto. Automatic finds should be checked before you rely on them.

### Sites (several surfaces in one project)

A project can hold several **sites**, for example different yards or quarries. Each site has its own surface (point cloud or DEM), volumes, map view and undo history. Sites can be in different coordinate systems and units.

- **Switch sites** with the **Site** drop-down above the volume list, the **Site** menu, or `Ctrl+PgUp` / `Ctrl+PgDown`.
- **Add a site:** click **+** (or **Site ▸ New Site…**, `Ctrl+Shift+N`) and choose its surface. A new site takes the surface file's name unless you type one. If you use **File ▸ Open Point Cloud / DEM** while the current site already has a surface, VolCalc asks whether to add the file as a **New Site** or **Replace Surface** (a re-survey of the same site).
- **Rename, change surface, remove:** the **⋯** button or the **Site** menu. Removing a site can't be undone; the surface file itself is never deleted.
- **Memory:** only the active site's surface is loaded when you open a project. The others load when you switch to them (from their processed-surface cache when available). At most 3 surfaces stay in memory; computed results are always kept.
- **Reports and exports for all sites:**
  - The PDF report's **Volumes to include** list has **All sites**. The report then opens with a totals-by-site table, has one summary table and overview map per site, and names the site on each volume page. If the sites use different native units, the summary uses the first chosen volume unit (e.g. yd³) so the totals add up.
  - **File ▸ Export ▸ Results CSV / JSON Report** ask whether to export this site or all sites; the all-sites CSV has a `site` column. GeoJSON offers all sites only when every site shares one coordinate system.
  - DXF/KML/SHP/GPKG and cut/fill GeoTIFF exports are per site.
- Projects saved by earlier versions open as a single site named after their surface file. Once saved with several sites, a project needs VolCalc 0.4 or later.

### Projects

**File ▸ Save Project** (`Ctrl+S`) writes a `.vcproj` file. It holds:
- each site's name, a reference to its surface file and the options used to load it
- every volume's perimeter, name, settings, display colours and visibility
- the 2D map view and 3D tilt
- the last computed numbers

**File ▸ Open Project** (`Ctrl+O`, or **Open Recent**) reloads the surface and recomputes every volume.

**Project folders.** **File ▸ New Project…** and **Save Project As…** ask for a project name and a location.
With **Create a project folder** ticked (the default), VolCalc makes one folder that holds everything:

```
North yard 2026-12\
  North yard 2026-12.vcproj     the project
  North yard 2026-12.vccache    processed surface (if saved with the project)
  data\                         surfaces, orthophotos, report logo (copies)
  exports\                      default place for CSV, GeoJSON, DXF, contours … exports
  reports\                      default place for PDF reports
```

- **Copying the data files:** **Copy the project's data files into its data folder** copies every surface (with its world file, `.aux.xml`, overviews and LAS index), the accuracy-assessment orthophotos and the report logo. The dialog lists them with their sizes and warns if the drive is short of space. Copying shows progress and can be cancelled. The originals are never moved or changed. The project then points at the copies, with paths stored relative to the project file, so the whole folder can be moved, zipped or shared.
- **Files added later:** if you load a surface or orthophoto from elsewhere, saving says so, and **File ▸ Gather Data Files into Project Folder…** copies it in.
- **Not now:** in the New Project dialog, **Not now** starts the project without saving it yet, as before.

- **The surface is referenced, not copied.** Its path is stored relative to the project, so you can move or share a folder holding both. If the surface can't be found, VolCalc asks you to locate it, or opens the volumes without it.
- **Changed volumes are flagged.** If recomputed volumes differ from the saved ones (for example, the surface file changed), VolCalc lists them.
- **Re-surveys:** open the project, then use **File ▸ Open Point Cloud / DEM** and choose **Replace Surface** to load the new survey. Every volume is recomputed with the same perimeters and settings. Use **Save Project As** to keep both dates.
- **Faster reopening (processed-surface cache):** with **File ▸ Save Processed Surface With Project** ticked (the default), saving also writes `<project>.vccache` (and `<project>.<site>.vccache` for each further site), which holds the gridded, gap-filled surface. Reopening then skips reading and processing the point cloud.
  - The cache is used only while it still matches the surface file and load options; otherwise the surface is reprocessed and the next save refreshes the cache.
  - If the surface file is missing, the cache alone opens the project, so you can share just the `.vcproj` + `.vccache`.
  - The cache is roughly the size of the LAZ file.
- **Unsaved changes:** the title bar shows `*`, and VolCalc asks before closing or opening another project.
- **Batch:** `volcalc report site.vcproj --out-csv volumes.csv` recomputes a saved project without the GUI, using the cache when it's valid (`--no-cache` to skip it). It computes every site; `--site "North yard"` (repeatable) limits it to some, and `--list-sites` lists them. With several sites, the CSV gets a `site` column, the JSON a list of sites, cut/fill GeoTIFFs one folder per site, and GeoJSON/DXF/KML/SHP/GPKG one file per site (`volumes_North_yard.dxf`, …). Add `--surface new_survey.laz` (with `--site` if there are several) to run it against a different survey.

Navigation: scroll to zoom, and drag on an empty part of the map (left or middle button) to pan. The map toolbar has **Full extent**, **Zoom to box** (drag a rectangle) and **Save image…** (PNG of the current view). Press `Z` to zoom to the selected volume and `Home` for the whole surface.

The 2D map is drawn with Qt (pyqtgraph) rather than matplotlib, so panning and zooming stay smooth with large surfaces and dense contours. *View ▸ Hardware-accelerated 2D map (OpenGL)* draws it on the graphics card instead; it is off by default, and VolCalc switches it back off by itself on computers without OpenGL (e.g. some remote desktops).

## Standalone Windows exe

Double-click `packaging\build_windows.bat` (needs x64 Python 3.11–3.13). It creates a build venv, runs PyInstaller and self-tests the result.

The first build takes a few minutes. Later builds reuse the build environment and PyInstaller's cache (in `.build-cache`):
- If only VolCalc's own code changed, the rebuild takes seconds, because VolCalc's code is copied into the app rather than re-analysed.
- A new library import, a library upgrade or a spec change re-runs the analysis automatically, taking about a minute.

Options (they can be combined, e.g. `build_windows.bat update clean`):
- `update`: install or upgrade the build libraries;
- `clean`: rebuild from scratch;
- `nozip`: skip the zip, which is now made with Windows' built-in `tar` and is much faster than before;
- `notest`: skip the frozen self-test.

If builds are still slow, Windows Security scanning every file is the usual cause: adding the project folder to its exclusions typically halves the time.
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
CAD/GIS outputs: `--out-dxf`, `--out-kml`, `--out-shp`, `--out-gpkg`, with `--contours INTERVAL` to add contours of each pile.
`--exclude areas.geojson` removes exclusion areas (vehicles, equipment) from the surface first.

Site contours: `volcalc contours site.laz contours.dxf --interval 0.5 --index 5 --smoothing light` (or a `.gpkg`, `.shp`,
`.geojson`; the surface can also be a project, with `--site NAME`, whose saved exclusion areas are applied).
`--clip boundary.geojson` keeps only the part inside a boundary; `--exclude FILE` interpolates across exclusion areas.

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
