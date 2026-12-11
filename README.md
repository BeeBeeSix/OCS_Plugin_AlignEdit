
# Open CAD Studio — AECC Alignment & Profile Editor Plugin

<img width="1893" height="1161" alt="image" src="https://github.com/user-attachments/assets/1808db4b-d0f2-43dc-9746-13ae3a1ad060" />

A hybrid **Rust + PySide6** plugin for **Open CAD Studio (OCS)** that provides an interactive **Plan & Profile Editor** for Civil 3D `AECC_ALIGNMENT`, `AECC_PROFILE`, and `AECC_TIN_SURFACE` entities.

## Features

- **Native Ribbon & Command Integration**: Registers the `ALIGNEDIT` command and a **Plan & Profile Editor** button in the Open CAD Studio ribbon.
- **Interactive Horizontal & Vertical Geometry Editing**:
  - Drag-and-drop **PI grips** (Plan view) and **PVI grips** (Profile view) with live station, tangent length, deflection angle, and grade recalculation.
  - Full support for **Spiral–Arc–Spiral** horizontal curves and **parabolic vertical curves** (`ParaCurve`).
  - Synchronized **Plan ↔ Profile station tracker** (`X+XX.XX` chainage) with perpendicular tick and cross-hair readout.
- **Multi-TIN Surface Sampling & Contours**:
  - Reads native `AECC_TIN_SURFACE` entities directly from the active OCS drawing (plus external LandXML 1.2, ASCII DXF, and XYZ/CSV point files).
  - Samples existing ground elevations along the alignment with real-time **Cut / Fill** depth and cross-section area statistics.
  - Generates live Plan contours (configurable minor interval; major = 5× minor) and exports them back into Open CAD Studio as elevated 2D `LwPolyline` entities on `_MAJR` and `_MINR` layers.
- **LandXML 1.2 Export**: Export edited horizontal alignments and vertical design profiles to standard LandXML 1.2 (`.xml`).

---

## Architecture

```text
OpenCADStudio.exe
  └── ocs_align_edit.dll (Rust cdylib, ocs_plugin_api)
        ├── Registers ribbon button & ALIGNEDIT command
        ├── Binds local TCP JSON-RPC bridge (127.0.0.1:<ephemeral_port>)
        └── Launches align_editor.py --ipc-port <port> (Anaconda Python / PySide6)
```
