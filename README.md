
# Open CAD Studio — AECC Alignment & Profile Editor Plugin - DRAFT & WIP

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
## Building & Installing

### 1. Configure `Cargo.toml`
Ensure `ocs_plugin_api` points to your local Open CAD Studio repository path:
```toml
[dependencies]
ocs_plugin_api = { path = "U:/GITHUB/MyOpenCADStudio/crates/ocs_plugin_api", features = ["host"] }
serde = { version = "1.0", features = ["derive"] }
serde_json = "1.0"
```

### 2. Build & Deploy Locally
Run the included PowerShell script to compile the release DLL and copy the plugin files into `%APPDATA%\OpenCADStudio\plugins\com.beebeesix.ocs-plugin-alignedit\`:

```powershell
.\scripts\LocalTesting.ps1
```

Or build and copy manually:
```powershell
cargo build --release
```
Copy these three files into `%APPDATA%\OpenCADStudio\plugins\com.beebeesix.ocs-plugin-alignedit\`:
- `target\release\ocs_align_edit.dll`
- `plugin.toml`
- `python\align_editor.py`

### 3. Python Interpreter Override (Optional)
By default, the plugin auto-discovers Anaconda/Miniconda (`CONDA_PREFIX`, `%USERPROFILE%\anaconda3`, `%LOCALAPPDATA%\anaconda3`, `C:\ProgramData\anaconda3`) and prepends Conda's `Library\bin` DLL directories to `PATH`.

To point to a specific Conda environment or Python executable, set the `OCS_ALIGNEDIT_PYTHON` environment variable:
```powershell
setx OCS_ALIGNEDIT_PYTHON "C:\Users\<user>\anaconda3\envs\civil\python.exe"
```

---

## Usage

1. Open a drawing containing an `AECC_ALIGNMENT` and/or `AECC_TIN_SURFACE` in **Open CAD Studio**.
2. Click **Plan & Profile Editor** on the ribbon (or type `ALIGNEDIT` on the command line).
3. **Load Alignment**: Click **Load AECC_ALIGNMENT** to read horizontal PIs and curves from the active drawing.
4. **Sample Surfaces & Contours**:
   - Switch to the **Surfaces** tab and click **Sample Surfaces along Alignment** (or **+ Add External Surface...**).
   - Adjust the **Minor interval (m)** in the top toolbar to preview contours in the Plan view.
   - Click **Push Contours to CAD** to write the major and minor contours back into Open CAD Studio as elevated 2D polylines.
5. **Edit Geometry**: Drag yellow PI circles in Plan or green PVI triangles in Profile, or edit values directly in the tables.

---

## License

GPL-3.0-only
