# VolCalc — LiDAR / DEM volume estimation

Draw (or import) a perimeter around a stockpile or pit, choose a base surface, and get cut / fill / net volume.
It works the same on LAS/LAZ point clouds and GeoTIFF DEMs. It also produces PDF site reports and exports to DXF, KML, Shapefile and GeoPackage.

## Install

```bash
python -m venv .venv && source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[all]"                                    # engine + GUI + reports + CAD/GIS exports
volcalc gui                                                # or: python -m volcalc gui path/to/cloud.laz
```

**Windows, no command line:** double-click **`run_volcalc.bat`** in the VolCalc folder. The first run creates a Python environment (`.venv-build`, shared with the exe build) and installs the libraries, which takes a few minutes; later runs start straight away, and libraries a new version needs are installed automatically. Drop a project, point cloud or DEM onto it to open that file. `run_volcalc.bat console` keeps a window open with any error messages, and `run_volcalc.bat update` upgrades the libraries. It needs the standard 64-bit Python 3.11–3.14 from python.org (the "Windows installer (64-bit)"); if several Pythons are installed it picks a suitable one, and it says which to install if none is. Libraries are only installed as ready-made packages, never compiled.

**Windows on ARM (Snapdragon) or an ARM64 Python:** `lazrs` (LAZ support) and VTK (3D view) have no ARM64 builds, so pip tries to compile them and fails with `link.exe not found`.
Use the **x64** Python installer from python.org instead; it runs on ARM PCs through emulation. To check which one you have, run `python -c "import platform; print(platform.machine())"`, which should print `AMD64`.

On Windows, if `rasterio` gives you trouble in a plain venv, install it from conda-forge first (`conda install -c conda-forge rasterio pyproj`) and then run the pip line.
You can also use the ArcGIS Pro Python environment (clone it first).

## GUI workflow

- Settings that need explaining have a small **ⓘ** icon beside them: hover over it (or click it) for a short description. In the **Results** panel, hover over a row's name for what the value means.

**The viewer** (middle) shows the site in **2D** or **3D**: switch with the **2D / 3D** buttons at its top right, **F3**, or **View ▸ 2D View / 3D View** (`Ctrl+2` / `Ctrl+3`). Both are the same scene: 2D looks at it straight down with no perspective, north up, and pans and zooms like a map (drag to pan, wheel to zoom); 3D rotates. Switching only moves the camera, so it's instant and keeps the tool you're using. Everything works in both: drawing (New Volume, Exclusion, Measure, Cross-Section: click points on the terrain; Edit Points: click anywhere on the screen), clicking a volume to select it, and dragging an outline's vertices. **Full Extent** shows the whole site; **Save Image…** saves the view as a PNG. The colour ramp of the surface's symbology shows at the right of the viewer's bar.

*View ▸ Classic 2D Map* shows 2D with the older flat map instead (for computers whose graphics struggle with the 3D scene); VolCalc uses it by itself where the 3D engine can't start (some remote desktops and virtual machines).

**Layers panel** (left): the **Site** drop-down (with **⋯** for the Site menu) and a tree of what the site holds, grouped under headings as in a point cloud editor (a heading shows only when it has something in it):
- **Point Clouds:** each point cloud (LAS / LAZ). Its tick shows its points; ⚙: point size and colours.
- **Surfaces:** the surfaces made from the point clouds, and the DEMs / DSMs, each at its own heights. **★** marks the one the volumes are measured on (right-click another ▸ **★ Use for Volumes**). After its point cloud is edited, a surface reads **(out of date)** with a **⟳** beside it: click it to regenerate the surface from the edited points.
- **Images:** the orthophoto.
- **Vectors:** **Volumes** ▸ each volume (with its net volume: click to select, Ctrl / Shift for several, double-click or **F2** on the name to rename, right-click for Settings, Compute, Zoom to, Duplicate, Select the Points Inside, Delete), exclusion areas, cross-sections, contours and the measurement.
- **Analysis:** **Changes** between surfaces (see [Datasets](#datasets-point-clouds-dems-and-dsms)), checkpoints and what the surface cleanup removed.

Using it:
- **Ticks:** the panel lists what's in the viewer, and each tick shows or hides it, in 2D and 3D alike. A heading's tick shows or hides everything under it. For an exclusion area, the tick turns it on or off (volumes are recomputed).
- **⚙** opens the selected layer's settings: **Point cloud** — point size, round points, colour (RGB, intensity, elevation, class, one colour) and palette; **Surface** — its symbology (hillshade, colour hillshade, elevation, intensity, RGB, orthophoto) with the palette and relief shading; Orthophoto Properties, the cleanup settings, the selected volume's settings, a dataset's properties, contour settings, the accuracy assessment, a section's profile.
- **Right-click** for its options (a heading: add what goes in it); **double-click** for its main action.
- **+** is the one place to add anything: **Data** (a point cloud, a DEM / DSM, an orthophoto), **Vectors** (a volume, an exclusion area, a cross-section, contours, a measurement), **Analysis** (checkpoints) and a **New Site…**. **−** (or **Delete**) removes the selected layer.
- Details that don't fit end in "…": hover over a layer for the full text. **View ▸ Layers Panel** (`Ctrl+L`) shows or hides the panel.

**Results panel** (right): the selected volume's results (or the total of several selected), any warnings, and the surface's details.

VolCalc opens on the **Home** tab. It has:
- **New Project…**, **Open Project…** and **Open Point Cloud / DEM…**;
- your **recent projects**: double-click one to open it, or right-click to show it in its folder, copy its path or remove it from the list;
- the **user guide (PDF)** and the **changelog**, with what's new in this version.

Opening anything switches to the viewer. Come back with the **Home** tab or **View ▸ Home** (`Ctrl+Shift+H`). The **Help** menu also opens the user guide (`F1`) and the changelog.

**The window:** the toolbar across the top has the main tools (Open, Save, New Volume, Exclusion, Measure, Cross-Section, Edit Points, Compute, Compute All, Accuracy, Report; hover for the shortcut, **View ▸ Toolbar** hides it). The viewer (2D or 3D) is in the middle, **Layers** on the left and **Results** on the right; both panels step aside on the Home tab. **View ▸ Dark Map Background** darkens the cross-section profiles (and the classic 2D map's frame).

1. **File ▸ Open Point Cloud / DEM…** (`Ctrl+Shift+O`; `.las`, `.laz`, `.tif`). For point clouds you choose grid cell size, cell statistic and class filter. Noise classes 7 and 18 are excluded by default. The same dialog has the **surface cleanup** (returns, intensity and elevation filters, noise, and objects on top of the piles: see [Surface cleanup and orthophotos](#surface-cleanup-and-orthophotos)).
   **Map symbology** (in the map toolbar, saved with the project): **Hillshade**, **Hillshade (colour)**, **Elevation**, **Intensity**, **RGB (true colour)** or **Orthophoto** (once the site has one). Elevation and intensity have a palette and a legend with the value range; **Relief** shades elevation, intensity or RGB with the hillshade. Intensity and RGB need a point cloud with those values; otherwise they are greyed out. The status bar also shows the intensity or RGB under the cursor. *View ▸ Colour hillshade* switches the map to the colour hillshade.
2. **New Volume** (`N`). Click vertices on the surface (2D or 3D). To finish, double-click, right-click or press **Enter**. **Backspace** undoes the last vertex and **Esc** cancels.
   The volume computes as soon as the polygon closes.
3. **Settings…** (`Ctrl+E` or double-click a volume) opens the Volume Settings dialog:
   - **Method**: **Grid** (default: the surface's cells) or **TIN of the points** (see [Grid or TIN](#grid-or-tin)).
   - **Base Surface**: Triangulated (Default), Fit Plane, Align with Average / Lowest / Highest point, Custom Altitude, each with a line saying when to use it.
   - **Display**: vertex/line colour and size, base and terrain colour and shader. Terrain above the base shows in the terrain colour (red), and the base, where it sits above the terrain, shows in the base colour (green).
   - **Advanced**: densified-perimeter base, vertex-Z search radius, polygon-Z vertices, void filling, σz uncertainty, the TIN's point limit, vertical-unit override.
4. **Edit a perimeter** (the selected volume, in 2D or 3D; click a volume to select it):
   - drag a vertex to move it
   - drag the hollow handle in the middle of an edge, or double-click the edge, to insert a vertex
   - right-click a vertex (or Ctrl+click it) to delete it

   The volume recomputes when you release. **Edit ▸ Undo / Redo** (`Ctrl+Z` / `Ctrl+Y`) covers every change to volumes: drawing, vertex edits, renames, settings, visibility, duplicate, delete and import. While drawing, `Ctrl+Z` removes the last point.
5. **3D** (the viewer's 3D button, **F3**) shows the same scene from an angle: the point cloud (or the surface), the cut/fill surfaces, and the layers' lines, labels and images laid on the terrain.
   - **Point cloud ⚙** (Layers panel; saved with the project): **Size** 1–12 px (changes instantly), **Round** points; **Colour by** Automatic (RGB if the cloud has it, otherwise intensity), RGB, Intensity, Elevation, Classification (ASPRS colours) or a single colour; **Palette** for intensity and elevation. Options that need data the cloud doesn't have are greyed out with a tooltip explaining why.
   - **Surface ⚙**: what the surface shows (as in 2D). Untick **Point cloud** to see only the surface, or **Surface** to see only the points.
   - **Checkpoints**: the accuracy assessment's surveyed points at their surveyed XYZ. Checkpoints are cones whose tip is the surveyed point, coloured by |Δz|; control points are grey cubes. Their names and Δz can be turned off in the Point cloud ⚙ window.
   - The camera always stays upright. **Lock tilt** (on by default) holds the viewing angle, so dragging only spins around the scene. Set the angle in the **Tilt** box, or untick the box to tilt freely. **Reset View** frames the site again.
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

   The other items in **File ▸ Export** write the results CSV, GeoJSON with settings (re-importable), a JSON report, a cut/fill GeoTIFF, contours only, the exclusion areas, the ★ surface or the orthophoto as a GeoTIFF, and the point cloud (with its edits, or colorized). The layers' right-click menus have the same **Export…** items. Any export that writes coordinates can write them in **another coordinate system**: see [Coordinate systems](#coordinate-systems).
9. **Rename** a volume by pressing `F2`, clicking the name of the selected volume, using the right-click menu, or editing the **Name** field in Settings. Names are kept unique automatically. The right-click menu also has Settings, Compute, Zoom to, Duplicate (`Ctrl+D`) and Delete.
10. **Select several volumes** with `Ctrl`+click, `Shift`+click or `Ctrl+A`. The results panel then shows their combined net volume, and Delete, Compute and Zoom act on all of them (one undo step for a multiple delete). Right-click ▸ **Export selected**, or **Volume ▸ Export Selected Volumes**, writes a PDF report, CSV, GeoJSON, JSON or DXF/KML/SHP/GPKG for just those volumes.

### Datasets: point clouds, DEMs and DSMs

A site can hold several datasets: point clouds from different flights, a DEM of the ground before the stockpile, a DSM, a design surface. **Site ▸ Add Data (Point Cloud, DEM, DSM)…** (`Ctrl+Shift+D`, also **File ▸ Add Data to This Site…** and **+** in the Layers panel) adds one. Opening a file (File ▸ Open, Open Recent or dragging it in) while a site has data adds it to the site too; a new site and replacing the ★ surface are their own commands (**+ ▸ New Site…**, **⋯ ▸ Replace the ★ Surface…**). Each dataset is matched to the site (reprojected to its coordinate system if needed and converted to its vertical unit) and shown at its own heights; every point cloud's points can be shown at once.

One dataset is the **★** one: the volumes, contours, profiles and measurements use its surface. Right-click another dataset for:
- **★ Use for Volumes**: make it the ★ dataset (the old one stays in the site; nothing is reloaded);
- **Compare with ▸**: the cut / fill between it and the ★ dataset or another one. The change is shown in the viewer (blue where material was added, red where it was removed) and listed under **Changes**; **Totals…** gives the gain, loss and net volume, with a threshold below which differences count as no change, and exports the difference as a GeoTIFF;
- **Properties…** (name, kind), **Zoom to**, **Point Cloud Display…**, **Remove from the Site**.

**Volume Settings ▸ Base Surface ▸ Surface Model** measures a volume down to another dataset (e.g. the ground surveyed before the pile was built) instead of a base made from its outline. Where it has no data under the polygon, that part is left out and the volume gets a warning.

Datasets are saved with the project (and copied into a project folder). Command line: `volcalc compute … --base-surface ground.tif` and `volcalc change later.tif earlier.tif [--polygons …] [--threshold 0.05] [--out-tif dz.tif]`.

### Editing points

**Edit Points** (toolbar, `P`) deletes, keeps or reclassifies points, as in a point cloud editor:
1. **Select:** click the corners of a shape **anywhere on the screen**, in 2D or 3D (not only on the points), then double-click, right-click or press Enter. Every point inside the shape is selected **through the whole depth of the view**: looking straight down (2D) that is the whole column; in 3D it is what the shape covers from where you're looking. The selection takes the points of **every point cloud that is shown** (untick one in the Layers panel to leave it out) and turns pink. The arrow beside the button also offers **the selected volume's outline** (also on a volume's right-click menu). **Esc** clears the selection.
2. **Act:** press **Delete** to delete the selected points, or right-click for **Keep Only the Selected Points**, **Set Class ▸** (e.g. 7, low point / noise, or 18, high noise, which surfaces leave out by default) and **Edit Points…**. The **Edit Points** window counts the selected points by class: untick classes to leave them alone, and add **only at or above / at or below** elevation limits (above a pile's top for steam, above the ground for a loader without the ground under it).

The edits are **kept with the project**: the point cloud file is never changed. They're saved beside the project file (in a `<project name>_edits` folder) and applied whenever the point cloud is read; **Undo** (`Ctrl+Z`) takes an edit back. **File ▸ Export ▸ Point Cloud with Its Edits…** (or right-click the point cloud) writes a new LAS/LAZ with them.

An edited point cloud's **Surface** reads **(out of date)** with a **⟳** beside it, and the Results panel shows a warning, until you click ⟳ to regenerate it from the edited points; make several edits first if you like. Hover over the point cloud for the list of its edits. If a point cloud file is replaced after it was edited, its edits no longer fit it and VolCalc says so when the project opens.

Command line (writes a new file): `volcalc edit-points site.laz --polygons area.geojson --zmin 108.5 --action cut` (or `--box xmin,ymin,xmax,ymax`, `--zmax`, `--classes 1,7`, `--action crop|classify --class 7`, `--out FILE`).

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

### Surface cleanup and orthophotos

- **Surface cleanup** is set when you open a point cloud (the cleanup part of the dialog) or afterwards with **Site ▸ Surface Cleanup…**, for point clouds and DEMs. The surface is rebuilt from its file with the new settings and the site's volumes are recomputed. The settings are saved with the project.
  - **Point filters** (point clouds): **Returns** (all, last returns to see through vegetation, or first returns), an **Intensity** range and an **Elevation** range (cuts birds, aircraft returns and deep multipath; the dialog shows the data's range).
  - **Remove isolated high and low points:** birds, dust and multipath below the ground. A point is noise when almost no other point lies near it in 3D (within the **tolerance** up or down). On a DEM, single-cell spikes and pits are removed.
  - **Remove objects on top of the piles** (loaders, trucks, people, steam): a ground classification that keeps the stockpiles. Something is an object where it is **steep-sided** (steeper than the **Steepest pile side**, 55° by default, which pile sides and peaks never are), **small** (narrower than the **Max object width**, 12 m by default), at least the **Min object height** above the surface, and drops off on nearly all sides. So a loader on a pile goes, but the pile's peak, its flat top and a face dug into it by a loader stay. Points floating more than the **Surface tolerance** above the result (steam over a pile, vegetation) are dropped too. The surface under a removed object is interpolated from the ground around it, as for an exclusion area.
  - **Check the result:** the map's **Removed by cleanup** layer (orange) shows where something was removed, the Results panel's surface details give the counts, and a volume with more than 1% of its area removed gets a warning. Where steam was so dense that no laser pulse reached the pile, there is no pile surface under it to keep: check the Removed layer and use an exclusion area or a different survey if needed. For a DEM, objects are only removed if they are steeper than the steepest pile side.
  - **Command line:** `--returns last`, `--intensity MIN,MAX`, `--z-range MIN,MAX`, `--remove-noise [--noise-tol 1.0]`, `--remove-objects [--max-object 12 --max-slope 55]` on `compute`, `contours`, `accuracy` and `profile`. `volcalc report` uses each site's saved cleanup.
- **Orthophoto** (**Site ▸ Add Orthophoto…**): a GeoTIFF (or other georeferenced image: JPEG 2000, PNG/JPEG with a world file and `.prj`, VRT…) of the site. It is reprojected to the surface's coordinate system if needed and read over the surface's area at up to a quarter of the surface's cell size.
  - **Colorizing, as in a point cloud editor:** while the **Orthophoto** layer is ticked (it is ticked when you add one), the viewer colours everything from it: the surfaces are draped with it and every point cloud's points take its colour. This happens on screen only: the points keep their own colours (untick the layer and they come back), and nothing is written to them. Points outside the image keep their usual colours.
  - **Writing the colours into the points** only happens when you ask: right-click the Orthophoto layer ▸ **Colorize a Point Cloud…** (or a point cloud ▸ **Colorize from the Orthophoto…**, **File ▸ Export ▸ Point Cloud Colorized from the Orthophoto…**) writes a new LAS/LAZ whose RGB comes from the orthophoto, with the cloud's edits. A cloud without RGB gets the same point format plus RGB. The colours are those of the orthophoto as VolCalc shows it (read at up to a quarter of the surface's cell size); the original file is never changed.
  - It also lies under the cut/fill on the PDF report's maps. The accuracy assessment uses it as its backdrop when it has no orthophoto of its own.
  - 16-bit and greyscale images are stretched to 8-bit for display; paletted images keep their colours.
  - It belongs to the site and is saved with the project (with a relative path, and copied into the project's data folder by **File ▸ Gather Data Files into Project Folder…**). **Site ▸ Remove Orthophoto**, or remove the layer, takes it off.

### Coordinate systems

- **Site ▸ Define Coordinate System…** says which coordinate system the surface's coordinates are in, when its file has none or the wrong one (US survey feet read as metres is the classic). Nothing is moved or reprojected; the units of areas and volumes follow the system, and the surface is rebuilt with it. The point cloud import dialog has the same **Define…** button.
  - **Find one** by searching the EPSG database (name, place or code: `colorado ftus`, `utm 18n`, `6428`), with the **UTM** helper (zone, hemisphere, datum), by typing an **EPSG code / WKT** (`6428+6360` sets the vertical datum too), or **from another file** (.prj, GeoTIFF, LAS/LAZ, vector file or VolCalc project). Favourites (★) and recently used systems are listed when the search is empty.
  - The **vertical datum** (NAVD88 in metres or US feet, ellipsoidal heights…) is chosen separately; it sets the elevations' unit and is used by the accuracy assessment.
  - The **Check** line compares the data's coordinates with the system's area of use. When the data lies outside it but fits the same system in other units, it offers that one (e.g. *Use EPSG:6428*).
  - The surface details show *(defined in VolCalc; the file says …)*. The definition is saved with the project. Command line: `--crs 6428` (or `6428+6360`, or `none`) on `compute`, `contours`, `accuracy` and `profile`.
- **Site ▸ Orthophoto Properties…** (or double-click the Orthophoto layer): the image's **coordinate system** (from its file, or defined), a **shift** east / north to line it up with the surface, **Clear black edges** (the black collar around a mosaic becomes transparent; dark shadows inside are kept), **Enhance contrast**, and **Export GeoTIFF** of the orthophoto as VolCalc shows it. A **Check** line says how much of the surface the image covers, so a misplaced image (wrong system or unit) shows up straight away. The settings are saved with the project.
- In the accuracy assessment, **Define…** beside the points' horizontal system opens the same search.
- **Latitude / longitude files** are accepted: a DEM or point cloud in a geographic system is measured in the **UTM zone at its centre** (same datum, same vertical datum), so distances, areas, volumes and the import resolution are in metres. VolCalc tells you when it does this, and the Layers panel marks the surface; the file isn't changed, and exports can be written back in latitude / longitude.
- **Exporting in another coordinate system:** vector exports (perimeters, contours, volumes GeoJSON, exclusion areas), rasters (cut/fill, surface and orthophoto GeoTIFFs) and point clouds offer **Same as the site** or **Another coordinate system** (the same search). x / y are reprojected; rasters are resampled onto a grid in the new system; a point cloud gets the new system in its header. Elevations stay as they are unless you pick another vertical datum: then they're converted, which needs the site's vertical datum and, between the ellipsoid and a geoid-based datum, the geoid grid (VolCalc offers to download it). KML is always latitude / longitude.

### Progress and cancelling

Loads, Compute All (many volumes or TIN), TIN volumes, Edit Points, point cloud exports and the PDF report show a small progress window (step, %, time taken and left) with **Cancel**. The viewer keeps panning, zooming and rotating meanwhile; menus, toolbar and panels wait while a job that changes the project runs. A cancelled load leaves the site as it was (**Site ▸ Reload the ★ Surface** loads it later); a cancelled Compute All keeps the volumes already done.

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
   - **Coordinate systems:** set the points' **horizontal** system (EPSG code, e.g. `6427`, or `6318` for NAD83(2011) lat/long) and **vertical** datum: same as the surface, **ellipsoidal heights** (GNSS), or NAVD88 / NGVD29 / CGVD2013 / EGM2008 or any vertical EPSG code. If the surface file doesn't carry a vertical datum, set it under **Surface ▸ Vertical** (saved per site).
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

Checkpoints are drawn in the viewer as cones at their surveyed elevation (the **Checkpoints** layer). On the map they are triangles coloured by |Δz| (control points as grey squares; **Tools ▸ Show Checkpoints on Map**). Points, marks and settings are saved per site in the project. Point clouds now also grid their **LiDAR intensity**, which is kept in the processed-surface cache. Caches saved by earlier versions have no intensity (and caches from before 0.6 have no per-point intensity or class for the 3D colour options): delete the project's `.vccache` file, and the point cloud is reprocessed (with intensity) the next time you open the project; saving rebuilds the cache. Loading a new surface for a site clears its target marks, since they were measured on the old surface.

Command line: `volcalc accuracy site.laz points.csv --horizontal intensity --control GCP3,GCP7 --survey-rmse-v 0.01 --target-v 0.05 --out-csv residuals.csv --out-pdf accuracy.pdf`. GNSS points in lat/long with ellipsoidal heights: `--points-crs EPSG:6318 --points-vcrs ellipsoid --surface-vcrs EPSG:5703` (add `--download-geoid` the first time); `--gcps gcps.csv` adds a file of control points. Without `--horizontal` it tests elevations only; `--horizontal ortho --ortho ortho.tif` finds targets in an orthophoto. Automatic finds should be checked before you rely on them.

### Sites (several surfaces in one project)

A project can hold several **sites**, for example different yards or quarries. Each site has its own surface (point cloud or DEM), volumes, map view and undo history. Sites can be in different coordinate systems and units.

- **Switch sites** with the **Site** drop-down above the volume list, the **Site** menu, or `Ctrl+PgUp` / `Ctrl+PgDown`.
- **Add a site:** **+ ▸ New Site…** in the Layers panel (or **⋯**, **Site ▸ New Site…**, `Ctrl+Shift+N`), then choose its first data. Opening a file while the current site has data adds the file to that site; for a re-survey of the same site use **⋯ ▸ Replace the ★ Surface…** (its volumes are recomputed on the new surface).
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

**New Project** starts blank: one empty site, with nothing carried over from the project that was open. Add data with **+** in the Layers panel, File ▸ Open or by dragging files in.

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
- **Re-surveys:** open the project, then load the new survey with **⋯ ▸ Replace the ★ Surface…** (or Site ▸ Replace the ★ Surface…). Every volume is recomputed with the same perimeters and settings. Use **Save Project As** to keep both dates.
- **Faster reopening (processed-surface cache):** with **File ▸ Save Processed Surface With Project** ticked (the default), saving also writes `<project>.vccache` (and `<project>.<site>.vccache` for each further site), which holds the gridded, gap-filled surface. Reopening then skips reading and processing the point cloud.
  - The cache is used only while it still matches the surface file and load options; otherwise the surface is reprocessed and the next save refreshes the cache.
  - If the surface file is missing, the cache alone opens the project, so you can share just the `.vcproj` + `.vccache`.
  - The cache is roughly the size of the LAZ file.
- **Unsaved changes:** the title bar shows `*`, and VolCalc asks before closing or opening another project.
- **Batch:** `volcalc report site.vcproj --out-csv volumes.csv` recomputes a saved project without the GUI, using the cache when it's valid (`--no-cache` to skip it). It computes every site; `--site "North yard"` (repeatable) limits it to some, and `--list-sites` lists them. With several sites, the CSV gets a `site` column, the JSON a list of sites, cut/fill GeoTIFFs one folder per site, and GeoJSON/DXF/KML/SHP/GPKG one file per site (`volumes_North_yard.dxf`, …). Add `--surface new_survey.laz` (with `--site` if there are several) to run it against a different survey.

Navigation: scroll to zoom, and drag on an empty part of the map (left or middle button) to pan. The map toolbar has **Full extent**, **Zoom to box** (drag a rectangle) and **Save image…** (PNG of the current view). Press `Z` to zoom to the selected volume and `Home` for the whole surface.

The viewer draws 2D and 3D with VTK (one scene, two cameras). The classic 2D map is drawn with Qt (pyqtgraph) rather than matplotlib, so panning and zooming stay smooth with large surfaces and dense contours. *View ▸ Hardware-accelerated Classic Map (OpenGL)* (shown while the classic map is in use) draws it on the graphics card instead; it is off by default, and VolCalc switches it back off by itself on computers without OpenGL (e.g. some remote desktops).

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
Surface cleanup: `--returns {all,last,first}`, `--intensity MIN,MAX`, `--z-range MIN,MAX`, `--remove-noise`, `--noise-tol`,
`--remove-objects` (loaders, trucks, steam on top of piles), `--max-object`, `--max-slope`.

Site contours: `volcalc contours site.laz contours.dxf --interval 0.5 --index 5 --smoothing light` (or a `.gpkg`, `.shp`,
`.geojson`; the surface can also be a project, with `--site NAME`, whose saved exclusion areas are applied).
`--clip boundary.geojson` keeps only the part inside a boundary; `--exclude FILE` interpolates across exclusion areas.

`--out-pdf report.pdf` (with `--title "…"`) writes a PDF report of the computed volumes.

For a saved project, `volcalc report site.vcproj --out-pdf report.pdf` writes the PDF report using the details saved in the project (`--no-3d` leaves out the 3D views), with each site's surface cleanup, exclusion areas and orthophoto. It accepts the same `--out-*` options.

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

   With **surface cleanup** on, a point cloud is read twice. The first pass grids the lowest point per cell (the ground, piles included) and counts points in small 3D boxes. Objects on top of the piles are the parts of that grid that rise above the surface's slope-limited lower envelope (steeper than the max pile slope), vanish under a flat opening as wide as the max object size, and drop off on nearly all sides. They are bridged by interpolating the ground around them. The second pass drops points in object footprints, points too far above or below the cleaned ground, and isolated points (noise), and grids the rest as usual.
2. **Perimeter elevations**: each vertex Z is sampled bilinearly from the surface, or as a median within a radius. Optionally the Z values stored on a 3D polygon are used instead. With *densified* sampling, the perimeter is sampled every N units so the base follows the actual toe.
3. **Base surface**
   - *Triangulated*: a constrained Delaunay TIN through the perimeter. It handles concave (L/U-shaped) polygons correctly.
   - *Fit Plane*: a least-squares plane. The plane RMSE and slope are reported.
   - *Average / Lowest / Highest*: a horizontal plane at that perimeter statistic.
   - *Custom*: a horizontal plane at your elevation.

   The base follows each part's **outer** outline. A **hole** in an outline (around a post or a building) is left out of the volume but doesn't shape the base, since its edge is usually on the pile; the results say so. An outline that **crosses itself** is split where it crosses and every part is measured, with a warning. Where an outline runs **past the surface**, the results give the share of its area that isn't measured.
4. **Integration**: `Σ (terrain − base) × cell area × coverage`. Coverage is the exact polygon/cell overlap, computed with shapely, so edge cells count partially and the integrated area equals the polygon area to machine precision. Positive values are **cut**, negative are **fill**, and **net = cut − fill** (the total volume).
   With **Method TIN** the volume is integrated on a TIN of the points instead (see [Grid or TIN](#grid-or-tin)).
5. **Diagnostics** (to judge how trustworthy a number is)
   - *Perimeter misfit*: terrain − base along the perimeter. A low RMSE means the base follows the ground at the toe of the pile.
   - *Sensitivity*: how much the volume changes per 1 unit of base-elevation error (= area). For example, 0.1 ft of base error on a 6,000 ft² pile is 22 yd³.
   - *Uncertainty*: with σz set, systematic ±σz·A and random ±σz·cell·√n.
6. **Units** come from the CRS (metres, international feet, US survey feet). Under **View ▸ Volume Units** you can add columns for yd³, m³, international ft³ and **US survey ft³** (the default is yd³ + m³). The first unit ticked is used in map labels. CSV exports always include every unit, and `--units yd3,usft3` sets what the command line prints.
   LAS files often carry no vertical CRS; in that case Z is assumed to be in the horizontal unit, and you can override it.

## Grid or TIN

Each volume is measured one of two ways (**Volume Settings ▸ Method**; on the command line `--method grid|tin`):

- **Grid** (the default): on the surface's cells, as above. It's fast, and the cut / fill map, profiles, report maps and uncertainty all come from it. Its answer depends a little on the cell size, the cell statistic and gap filling, and sparse or uneven points are spread over whole cells.
- **TIN of the points:** the point cloud's own points are joined into triangles (Delaunay), and each triangle is measured down to the same base and clipped exactly to the outline. A triangle that crosses from cut to fill is split where it crosses. There is no cell size, smoothing or gap filling: every point counts at its own position. It needs a point cloud as the ★ surface.
  - **The same points as the grid:** the import's class filter (noise classes 7 and 18 out by default), your point edits and the cleanup's point filters. Points the cleanup removed as noise or as objects on top are left out, and so are points in exclusion areas; the TIN bridges those places.
  - **Large clouds:** up to 2 million points around an outline are used (Volume Settings ▸ Advanced ▸ TIN: most points); above that, an even sample, and the results say so. The points are read from the file once for all of a site's TIN volumes.
  - **The grid as a cross-check:** the Results panel shows the grid's total volume for the same outline and base, and the TIN's difference from it. On good data the two agree within a fraction of a percent. A difference of more than a few percent points to stray points, an outline running past the data, or a grid that's too coarse.
  - **Point edits** count straight away: the TIN reads the edited points, so it doesn't wait for ⟳ (the cross-check grid does).
  - The TIN figure is the one reported in the results, totals, tonnage, exports and PDF report (with the method and the grid's figure); the cut / fill colours on the map stay the grid's.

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

The synthetic scene is on tilted ground (EPSG:6428, US ft) with a cone, a paraboloid, a pit, a LiDAR dropout hole and noise points.
The volumes match the analytic values to within 0.2% on the DEM and 0.5% on the noisy point cloud.
