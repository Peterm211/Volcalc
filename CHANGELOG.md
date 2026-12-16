# Changelog

All notable changes to VolCalc are listed here. Dates are YYYY-MM-DD.

## [0.8.0] — 2026-12-15

### Changed
- **Drawing a volume in the 3D view:** the points you click are small dots of a fixed size on screen, instead of
  yellow balls sized to the site that looked huge when zoomed in.
- **Toolbar.** The main tools are now one click away above the map: Open, Save, New Volume, Exclusion, Measure,
  Cross-Section, Compute, Compute All, Accuracy and Report (tooltips give the shortcuts; **View ▸ Toolbar** hides
  it). Tools that need a surface are greyed out until one is open, and Compute until a volume is selected.
- **Results panel.** The results table, warnings and surface details have their own panel under **Layers &
  Volumes**, so about ten result rows show on a 1366 × 768 screen (about six before). The volume buttons are one
  row. The side panels run the full height of the window; the cross-section panel sits under the map only.
- **Home tab** uses the whole window: the side panels step aside and come back, at the same size, on the map.
- **File ▸ Export** submenu holds the exports (Results CSV, Volumes GeoJSON, JSON Report, Cut/Fill GeoTIFF,
  Perimeters & Contours, and Contours Only, which was Tools ▸ Export Contours).
- **Light map background.** The frame around the surface on the 2D map and the cross-section profiles are light,
  like the rest of the window. **View ▸ Dark Map Background** brings back the dark look (remembered).
- **Base surface choices** in Volume Settings each have a line saying what they do and when to use them.
- **Faster 2D map.** The map is now drawn with Qt (pyqtgraph) instead of matplotlib. Panning and zooming are
  smoother, especially with contours: on a 3000 × 3000 test surface with about 70,000 contour lines, a full-extent
  frame went from about 650 ms to about 40 ms, and a zoomed-in frame from about 160 ms to about 12 ms. Everything on
  the map works as before: symbology and legend, volumes, editing, exclusion areas, contours and labels,
  measurements, checkpoints and the layers panel.
- **Map toolbar:** **Full extent**, **Zoom to box** (drag a rectangle) and **Save image…** (PNG of the current
  view) replace matplotlib's navigation toolbar. The mouse wheel zooms and dragging an empty part of the map pans,
  as before. `Home` and `Z` are unchanged.
- Map axes show plain coordinates (3000150, not 3.00015e+06), with as many decimals as the tick spacing needs.

### Added
- **Edit exclusion areas after drawing them.** Double-click inside an area (or right-click it ▸ **Edit outline**,
  also in the Layers panel) and drag its vertices, as for a volume: drag a hollow midpoint handle or double-click an
  edge to add a vertex, right-click or Ctrl+click one to delete it, and Esc, Enter or a click outside to finish. The
  surface and the volumes the area touches are recomputed after each change, and each change is one undo step. An
  outline dragged across itself is tidied into a single area.
- **Tonnage.** Each volume can have a material and bulk density (**Volume ▸ Material & Density…**, `Ctrl+M`, for
  all selected volumes; or the **Material** tab of Volume Settings). There are presets of typical loose densities,
  and the density can be entered in t/m³, US ton/yd³, lb/ft³ or kg/m³. Tonnage = net volume × density, shown in
  tonnes or US tons (**View ▸ Mass Unit**):
  - in the results panel, the selection total and the PDF report (summary column, totals and each volume's page);
  - in the CSV (`material`, `density_t_m3`, `tonnage_t`, `tonnage_us_tons`) and JSON exports.
  - Changing a density needs no recompute. Command line: `--density` (number in t/m³, or with a unit, e.g.
    `1.4ton/yd3`) and `--material`.
- **Volume uncertainty from the accuracy assessment.** Volumes without their own σz now use the site's RMSEV
  (open-terrain checkpoints) from the Accuracy Assessment, updating as checkpoints are marked.
  - Each volume gets ±1σ and ±95%: a surface term (σz × area, conservative) combined with a base-fit term
    (perimeter misfit RMSE × area for Triangulated and Fit Plane bases).
  - It is shown in the results panel and the report (summary column, totals and an explanation on each volume's
    page), and in the CSV (`uncertainty_1sigma`, `uncertainty_95`, `uncertainty_pct`, …) and JSON exports.
  - Totals add the shared surface terms and combine the base terms; all-sites totals combine the sites.
- **Cross-sections** (**Tools ▸ Cross-Sections**, `Ctrl+Shift+X`; **Draw Cross-Section**, `S`). Draw a line on
  the map to get a profile of the surface and of the base surface of every volume it crosses, with cut and fill
  shaded and the cross-sectional cut and fill areas.
  - Hovering shows chainage, elevation and cut/fill depth, with a marker on the map.
  - Vertical exaggeration can fit the panel or be a fixed ratio. Profiles export as CSV or PNG.
  - Sections (A–A′, B–B′…) appear in the Layers list, can be renamed or deleted, are saved per site and follow
    undo. The PDF report has a **Cross-sections** option (a map of the lines and every profile).
  - Command line: `volcalc profile SURFACE --line "x1,y1 x2,y2" [--polygons FILE] --out-csv/--out-png`;
    `volcalc report` includes saved sections.
- **Vertical and horizontal coordinate systems for surveyed points (accuracy assessment).** The point import now
  sets the points' horizontal system (any EPSG code, including latitude/longitude) and their vertical datum: the
  surface's, GNSS ellipsoidal heights, NAVD88 (m / US ft / ft), NGVD29, CGVD2013, EGM2008, EGM96 or any vertical
  EPSG code.
  - The surface's vertical datum, when its file doesn't carry one, is set in the same window and saved per site.
  - Points are converted with PROJ, using the most accurate transformation whose geoid model is installed; the
    others can be picked from a list. A missing geoid grid (e.g. GEOID18, `us_noaa_g2018u0.tif`) is reported, never
    silently replaced by a conversion that ignores the geoid. **Download geoid model** fetches it from cdn.proj.org,
    **Add grid file…** uses a copy you have.
  - The preview shows the first point before and after conversion and the median surface-minus-point difference,
    with a warning when it is large (a wrong datum or unit). An **extra vertical offset** can be added.
  - The choices are remembered for the next import; the conversion used is written in the summary, the CSV export
    and the PDF report.
- **Add GCPs to checkpoints.** With points loaded, a new file's points can be added instead of replacing them, and
  the import can mark every point as a checkpoint or a control point (GCP), besides the automatic choice from the
  description. Command line: `--gcps FILE`, `--points-vcrs`, `--surface-vcrs`, `--z-offset`, `--download-geoid`.
- **View ▸ Hardware-accelerated 2D map (OpenGL)** draws the map on the graphics card. It is off by default and
  remembered between sessions. On computers without OpenGL (e.g. some remote desktops) it switches itself back off
  and says so in the status bar.

### Fixed
- **Python 3.10:** cross-section profiles used syntax that needs Python 3.11.
- **Tests no longer touch your own settings** (recent projects, units, window layout): they keep them in a
  temporary folder (`VOLCALC_SETTINGS_DIR`).
- **3D view jiggling while dragging.** With *Lock tilt* on (the default), every mouse move was drawn twice: first
  at the tilt the drag moved to, then snapped back, so the view bounced up and down. Rotation now applies the tilt
  rule before drawing, giving one steady frame per move. Mouse positions are also passed to the 3D view without
  the half-pixel rounding that made drags step unevenly with Windows display scaling (125 %, 150 %), and the 3D
  view no longer redraws itself five times a second when nothing changes.
- **Hardware-accelerated map:** turning OpenGL on while contours were shown made them disappear until the layer
  was switched off and on again. The OpenGL mode now draws with Qt's own OpenGL painter, so every layer looks
  exactly as on the standard renderer (line widths and smoothing included, which the previous OpenGL path
  ignored). Map labels are now drawn as small pre-rendered images, so they stay crisp on both renderers.
- **Windows build:** a fast build that reused an older build environment made an exe that stopped on start with
  "No module named 'pyqtgraph'". `build_windows.bat` now installs missing libraries by itself, the build stops with
  a clear message if any are still missing, and the build check also loads the desktop app's modules (the
  self-test only covered the command-line tool).

### Notes
- New dependency: **pyqtgraph** (MIT), part of the `[gui]` extra and bundled in the Windows build. Matplotlib is
  still used for the PDF report maps, colour palettes and the accuracy charts.

## [0.7.0] — 2026-12-14

### Added
- **Home tab.** VolCalc opens on a start page:
  - New Project…, Open Project… and Open Point Cloud / DEM….
  - **Recent projects**, with each project's modified date and folder; missing ones are greyed. Double-click to
    open; right-click to show it in its folder, copy its path or remove it from the list.
  - **User guide (PDF)** and **Changelog**, plus "What's new" for the installed version.
  - The name, sites and volumes of the open project.
  - Opening a project or surface switches to the map; View ▸ Home (`Ctrl+Shift+H`) comes back. Projects still
    remember whether the 2D map or the 3D view was showing.
- **Help menu:** User Guide (PDF) (`F1`), Changelog, About VolCalc. The Windows program includes the user guide and
  the changelog.
- **Layers & Volumes panel.** The right-hand panel lists the map's layers above the volumes: the surface (with
  its symbology), volumes, contours, exclusion areas (each area below), checkpoints and the measurement.
  - Each layer has a show/hide tick. For an exclusion area the tick turns it on or off.
  - Double-click for the main action; right-click for options (symbology, contour settings, export, zoom to,
    rename…).
  - **+** adds a layer; **−** or Delete removes contours, an exclusion area or the measurement.
- **Project folders.** **File ▸ New Project…** and **Save Project As…** open a dialog with the project name and
  location, and can create a folder for the project: the `.vcproj`, its processed-surface cache, and `data`,
  `exports` and `reports` subfolders.
  - **Copy the project's data files into its data folder** copies the surfaces (with world files, `.aux.xml`,
    overviews and LAS indexes), the accuracy-assessment orthophotos and the report logo. The dialog shows each file
    with its size and warns about free space; the copy shows progress and can be cancelled. Originals are never
    moved. The project then points at the copies, with relative paths, so the folder can be moved or shared as one.
  - Exports and PDF reports default to the project's `exports` and `reports` folders.
  - Saving notes any data files outside the folder; **File ▸ Gather Data Files into Project Folder…** copies
    them in.
  - **Not now** in the New Project dialog starts a project without saving it, as before.
- **2D map symbology** (Symbology list in the map toolbar, saved with the project and remembered as the default):
  hillshade, colour hillshade, elevation, LiDAR intensity, or RGB true colour.
  - Elevation and intensity take a palette and show a legend with the value range.
  - **Relief** shades elevation, intensity or RGB with the hillshade.
  - The status bar shows the intensity or RGB under the cursor.
  - Choices the surface can't support are greyed out with a tooltip.
- **Measure tool** (Tools ▸ Measure, `M`), in a panel that updates as you move the mouse, with Copy:
  - **Distance:** horizontal length, length along the ground (3D), slope distance, Δz, grade (% and °), min/max
    elevation, and per segment its length, Δz, grade and grid azimuth.
  - **Area:** 2D area (with acres or hectares), surface (3D) area, perimeter, and min/mean/max elevation.
  - **Point:** spot elevations, with the distance and Δz between consecutive points.
  - Heights are converted to the horizontal unit for 3D values when the units differ.
- **Site contours** (View ▸ Contours, `Ctrl+Shift+C`; Tools ▸ Contours…, or + in the Layers list):
  - Automatic or chosen interval, index contours with labels that follow the zoom, base elevation and smoothing.
  - A layer of their own: hide them with the tick, or remove the layer to take them off the map (saved with the
    project). A new project starts without contours.
  - Fast to draw: only contours in view are drawn, simplified to the screen's resolution. When zoomed out, the
    smallest loops are left out (index contours first) until you zoom in, so rough surfaces with tens of thousands
    of contour loops still pan and zoom smoothly.
  - Export to DXF (`C-TOPO-MINR` / `C-TOPO-MAJR` / `C-TOPO-TEXT`), GeoPackage, Shapefile or GeoJSON, always with
    every line at full detail.
  - Optional on the PDF report maps.
  - New command: `volcalc contours SURFACE OUT [--interval --index --base --smoothing --clip --exclude]`.
- **Exclusion areas** (Tools ▸ Exclusion Areas; draw with `X`): remove vehicles, equipment or people from the
  surface.
  - Inside an area the ground is interpolated from its surroundings, and the volumes it touches are recomputed.
  - Areas are hatched on the map and in reports. Right-click one (on the map or in the Layers list) to turn it off,
    rename or delete it. They can be imported from GIS files, and every change can be undone.
  - Each volume reports its excluded area (results, report, CSV, JSON).
  - Areas are saved per site in the project. `volcalc compute --exclude FILE`; `volcalc report` and
    `volcalc contours` apply saved areas.
- **Checkpoints and GCPs in the 3D view**, at their surveyed XYZ:
  - Checkpoints are cones whose tip is the surveyed point, coloured by |Δz| as on the 2D map; control points are
    grey cubes.
  - Labels give the name and Δz.
  - **Checkpoints** / **Labels** toggles in the 3D toolbar.
- **RGB drape** for the 3D surface layer.

### Changed
- **Faster Windows builds.**
  - The desktop app and the command line share one PyInstaller analysis instead of two, which halves a full build.
  - VolCalc's own code is copied into the program and compiled after the build instead of being analysed, so a
    rebuild after a code-only change takes seconds instead of minutes.
  - The cached analysis is reused between builds. A PyInstaller quirk with the exclude list had made it rebuild
    every time.
  - The lists of lazily imported library modules are cached.
  - `build_windows.bat` reuses its build environment (`update` reinstalls the libraries) and keeps PyInstaller's
    cache in `.build-cache`. It prints only warnings and zips with Windows' built-in `tar`. New options: `clean`,
    `update`, `nozip`, `notest`.
  - The GitHub workflow caches downloaded packages and PyInstaller's work folder.
  - Measured on Linux: a full build fell from 2 min 13 s to 1 min 9 s, and a rebuild after a code change from
    2 min 13 s to 4 s.
- Point clouds with colour keep a mean RGB per cell (stored in the processed-surface cache). Caches from earlier
  versions open as before, without RGB: delete the `.vccache` to rebuild it.
- Intensity and RGB images fill empty cells between points from the nearest cell (up to 3 cells), so sparse
  clouds don't look speckled.
- *View ▸ Colour hillshade* switches the map's symbology to the colour hillshade.
- Volume CSV exports have a new last column, `excluded_area`.

### Fixed
- Recomputed volumes that differ from the saved ones only by numerical noise (under 0.001 volume units) no longer
  trigger the "Volumes changed since the project was saved" message.
- The site list updates its volume count as soon as volumes are added or deleted.

## [0.6.0] — 2026-12-11

### Added
- **3D view display options** (second row of the 3D toolbar, saved with the project and remembered as the default):
  - **Point size** 1–12 px, applied instantly without rebuilding the scene, and **round points**.
  - **Point colour**: automatic, RGB, intensity, elevation, ASPRS classification or a single chosen colour.
  - **Palettes** for intensity and elevation (viridis, cividis, plasma, inferno, magma, turbo, terrain, gist earth,
    greys, …) with a colour bar.
  - **Surface layer** draped on the terrain mesh: the 2D map's hillshade (grey or colour, kept in step with
    *View ▸ Colour hillshade*), the DEM coloured by elevation, or the intensity raster. Points can be hidden to
    show only the surface.
  - Options the data can't support are greyed out with a tooltip.

### Changed
- Point clouds keep per-point intensity and classification for the 3D view; the processed-surface cache stores
  them. Caches saved by 0.5.x still open, but RGB/intensity/class colouring falls back to what they contain:
  delete the `.vccache` to rebuild it.
- The 2D map and the 3D view share one hillshade function, so the draped hillshade matches the map exactly.

## [0.5.1] — 2026-12-11

### Changed
- **Report map labels no longer overlap.** On the overview maps (volume names and net volumes) and the accuracy
  residual map (checkpoint names), each label is placed where it collides least:
  - with the other labels, the points, the residual arrows, the scale bar and the north arrow
  - while staying inside the map
  - Labels in crowded areas are placed first.
  - A label moved away from its point or volume gets a thin leader line.
  - If labels still can't all fit, their font is reduced step by step, down to a readable minimum (5 pt for
    volume labels, 4.8 pt for checkpoint names).

## [0.5.0] — 2026-12-10

### Added
- **Accuracy assessment against GCPs / checkpoints** (Tools ▸ Accuracy Assessment, `Ctrl+Shift+A`), vertical
  and horizontal, following the ASPRS Positional Accuracy Standards for Digital Geospatial Data, Edition 2,
  Version 2 (2024).
  - **Point files:** load CSV/TXT in P,N,E,Z,D or P,E,N,Z,D order (header recognised; otherwise the order that
    fits the surface is chosen). Points can be in another coordinate system (reprojected) or other elevation units.
  - **Control points** (used in processing) are listed but not counted. "GCP" / "control" in the description sets
    this automatically.
  - **Cover:** open (NVA) or vegetated (VVA), reported separately.
  - **Vertical residuals** (surface − survey), with flags for steep ground, gap-filled voids and points outside the
    surface.
  - **Horizontal residuals** from targets marked in a zoomed view on a hillshade, LiDAR intensity or orthophoto
    backdrop. **Snap to target** moves a click to the target's centre: a bright square or disc's centroid, or a
    checkerboard's crossing point. **Find all** searches near every unmarked point.
  - **Statistics:**
    - RMSEx, RMSEy, RMSEH, RMSEz and RMSEV (NVA / VVA), and RMSE3D, with means and standard deviations. With the
      survey accuracy entered, each RMSE is given both from the residuals alone and with the survey included.
    - The checkpoint survey accuracy can be added in quadrature.
    - With a target class: pass/fail, the 25% mean-error check and blunder detection (over 3× the target).
    - Optional legacy NSSDA 95% values.
    - The report statement in the form ASPRS asks for, including the reduced-checkpoint wording under 30
      points.
  - Checkpoints drawn on the map, coloured by |Δz| (Tools ▸ Show Checkpoints on Map).
  - **Export CSV** (residuals per point, then a table of every RMSE value), and an **Accuracy assessment** section in the PDF report (statistics, statement, residual
    map and table). A project with checkpoints but no volumes gives an accuracy-only report.
  - Points, marks and settings are saved per site in the project.
- **`volcalc accuracy SURFACE POINTS`** on the command line, with `--horizontal intensity|ortho` to find targets
  automatically, and `--out-csv/-json/-pdf`. `volcalc report` includes saved assessments in the PDF
  (`--no-accuracy` to leave them out).
- **Point clouds now grid LiDAR intensity** alongside elevation, and record which cells were gap-filled. Both are
  saved in the processed-surface cache.
- Docs: new section 4.11 and a command-line section; README section "Accuracy assessment".

### Changed
- Loading a new surface for a site clears its checkpoints' target marks (they were measured on the old surface).
- Caches saved by 0.4.x still load, but without intensity. To use the intensity backdrop, delete the project's
  `.vccache` file so the point cloud is reprocessed on the next open.

## [0.4.0] — 2026-12-07

### Added
- **Several sites in one project.** Each site has its own surface (point cloud or DEM), volumes, map view
  and undo history. Sites can use different coordinate systems and units.
  - A **Site** drop-down above the volume list, with **+** (new site) and **⋯** (rename, change surface,
    remove).
  - A **Site** menu: New Site… (`Ctrl+Shift+N`), Rename Site…, Change Site Surface…, Remove Site…,
    Next / Previous Site (`Ctrl+PgDown` / `Ctrl+PgUp`), and a list of sites to jump to.
  - A new site takes its surface file's name unless you type one.
  - **File ▸ Open Point Cloud / DEM** asks whether to add the file as a **New Site** or **Replace Surface**
    when the current site already has a surface.
  - The window title shows the active site when a project has more than one.
- **Sites load on demand.** Opening a project loads only the active site's surface; the others load when
  you switch to them. At most 3 surfaces stay in memory; computed results are always kept, so switching
  back to an unloaded site doesn't recompute its volumes.
- **Processed-surface cache per site:** `<project>.vccache` for the first site and
  `<project>.<site>.vccache` for each further site. Save As copies the caches of sites that aren't loaded,
  and removing a site deletes its cache on the next save.
- **All-sites PDF report.** "All sites" in the report's volume list gives:
  - a totals-by-site table
  - a summary table and overview map for each site, with that site's surface details
  - the site's name on each volume page

  If the sites use different native units (e.g. US feet and metres), the summary tables use the first unit
  chosen under View ▸ Volume Units so the totals add up. Each volume page still shows its native unit.
- **All-sites CSV / JSON / GeoJSON export.** The export asks whether to export this site or all sites. The
  CSV gains a `site` column and the JSON a list of sites. GeoJSON offers all sites only when every site
  shares one coordinate system.
- **Command line:**
  - `volcalc report` computes every site in a project.
  - `--site NAME` (repeatable) limits the run to some sites, and `--list-sites` lists them.
  - With several sites:
    - the CSV gets a `site` column and the JSON a list of sites
    - cut/fill GeoTIFFs go to one folder per site
    - DXF/KML/SHP/GPKG are written one file per site (`<name>_<site>.<ext>`)
    - GeoJSON is one file per site unless all sites share a coordinate system
  - The PDF covers all the sites that ran.
- Docs: new section 4.7 "Sites: several surfaces in one project"; README section "Sites".

### Changed
- **Project file format version 2.** Projects now store a list of sites; the map extent and selected
  volume are saved per site. Version 1 projects (0.3.x) open as a single site named after their surface
  file, and their `.vccache` is still used. **A project saved by 0.4.0 can't be opened by 0.3.x.**
- `volcalc report --surface` with a multi-site project needs `--site` to say which site it replaces.
- The report dialog's free-text "Site" field is now labelled **Location**, so it isn't confused with
  project sites. It is stored and printed exactly as before.
- Docs sections 4.7–4.9 are renumbered 4.8–4.10.

## [0.3.1] — 2026-12-04

### Added
- **Select several volumes** in the volume list with `Ctrl`+click, `Shift`+click or `Ctrl+A`
  (Edit ▸ Select All Volumes).
  - Selected volumes are outlined more heavily on the map. The volume being edited (with vertex handles)
    is the one clicked last.
  - The results panel adds the selection's combined net volume, e.g. "3 selected — total net 1,659.9 yd³".
  - **Delete** removes every selected volume after one confirmation that lists them, as a single undo step.
  - **Compute** (`F5`) and **Zoom to** (`Z`) work on the whole selection. The buttons show the count,
    e.g. "Delete (3)".
- **Export only the selected volumes:**
  - right-click ▸ **Export selected**, or **Volume ▸ Export Selected Volumes**
  - covers the PDF report, results CSV, GeoJSON, JSON, and perimeters & contours (DXF, KML, SHP, GPKG)
- **"Selected volumes (N)" option** in the PDF report and Export Perimeters & Contours dialogs. It is
  chosen automatically when several, but not all, volumes are selected.
- The CSV, GeoJSON and JSON exports ask "Selected or All?" when several, but not all, volumes are selected.
- The right-click menu adapts to a multiple selection: Compute *n* volumes, Zoom to *n* volumes,
  Export selected, Select all, Delete *n* volumes.

### Changed
- The scope option "Selected volume only" is now "Selected volumes" and covers the whole selection.
- Suggested export file names start in the last-used folder and use the project name. They end in
  `_selected`, or in the volume's name, when exporting a selection (previously `volumes.<ext>` in the
  current folder).
- The status bar says how many volumes were exported.
- Volume ▸ Compute is now **Compute Selected**.

## [0.3.0] — 2026-12-03

Initial public release.
