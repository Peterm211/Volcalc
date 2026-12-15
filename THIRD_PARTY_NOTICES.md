# Third-party software

VolCalc's own code is under the MIT License (see `LICENSE`). It uses the open-source libraries below, which keep
their own licences. The standalone Windows build (`dist\VolCalc\`) bundles them, in the `_internal`
folder; each package's full licence text is in its `*.dist-info` folder there.

| Library | Used for | Licence |
|---|---|---|
| Qt for Python (PySide6, shiboken6) and Qt | desktop interface | LGPL-3.0 (or GPL-2.0/3.0) |
| VTK | 3D rendering | BSD-3-Clause |
| pyqtgraph | 2D map drawing | MIT |
| PyVista, pyvistaqt | 3D scenes | MIT |
| QtPy | Qt binding layer | MIT |
| NumPy | arrays | BSD-3-Clause (and bundled MIT/Zlib/0BSD/CC0 parts) |
| SciPy | interpolation, image processing | BSD-3-Clause |
| Matplotlib (incl. DejaVu fonts) | report maps, colour palettes, charts | Matplotlib licence (PSF-based); DejaVu fonts: Bitstream Vera licence |
| contourpy | contours | BSD-3-Clause |
| Shapely (GEOS) | geometry | BSD-3-Clause (GEOS: LGPL-2.1) |
| rasterio (GDAL) | GeoTIFF / DEM reading and writing | BSD-3-Clause (GDAL: MIT) |
| pyogrio (GDAL) | Shapefile / GeoPackage | MIT (GDAL: MIT) |
| pyproj (PROJ) | coordinate systems | MIT (PROJ: MIT) |
| affine | raster transforms | BSD-3-Clause |
| laspy, lazrs | LAS/LAZ reading | BSD-2-Clause, MIT |
| ReportLab | PDF reports | BSD |
| ezdxf | DXF export | MIT |
| Pillow | images | MIT-CMU |
| pooch | used by PyVista | BSD-3-Clause |

**Qt / PySide6 and GEOS (LGPL).** The Windows build keeps these as separate, replaceable library files
(the program is a folder, not a single packed exe), as the LGPL requires. Their source code is available
from <https://www.qt.io/download-open-source>, <https://code.qt.io/cgit/pyside/pyside-setup.git/> and
<https://libgeos.org>. To use a different Qt or GEOS build, replace the corresponding library files in
`_internal`.
