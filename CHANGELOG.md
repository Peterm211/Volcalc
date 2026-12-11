# Changelog

All notable changes to VolCalc are listed here. Dates are YYYY-MM-DD.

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
