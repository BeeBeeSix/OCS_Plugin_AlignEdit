use std::io::{BufRead, BufReader, Write};
use std::net::{TcpListener, TcpStream};
use std::path::PathBuf;
use std::process::Command;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Mutex, OnceLock};
use std::thread;

use ocs_plugin_api::export_plugin;
use ocs_plugin_api::host::{
    document::EntityType, BuiltinPlugin, HostApi, PluginRequestSender,
};
use ocs_plugin_api::ipc::protocol::{PluginRequest, PluginResponse};
use ocs_plugin_api::manifest::{ApiVersion, PluginManifest};
use ocs_plugin_api::ops::{OpApply, OpItem, OpItemOutcome, OpRequest};
use ocs_plugin_api::ribbon::{
    CadModule, IconKind, ModuleEvent, RibbonGroup, RibbonItem, ToolDef,
};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

// ── Manifest & Ribbon ────────────────────────────────────────────────────────

static MANIFEST: PluginManifest = PluginManifest {
    id: "com.beebeesix.ocs-plugin-alignedit",
    name: "AECC Alignment & Profile Editor",
    version: "0.1.0",
    description: "Interactive Plan & Profile editor for AECC_ALIGNMENT and TIN surfaces",
    api_version: ApiVersion { major: 46 },
    ribbon_order: 130,
    xdata_apps: &[],
    command_prefixes: &["ALIGNEDIT"],
};

struct AlignEditModule {
    groups: Vec<RibbonGroup>,
}

impl AlignEditModule {
    fn new() -> Self {
        Self {
            groups: vec![RibbonGroup {
                title: "Alignment & Profile",
                tools: vec![RibbonItem::LargeTool(ToolDef {
                    id: "alignedit.open",
                    label: "Plan & Profile\nEditor",
                    icon: IconKind::Glyph("📐"),
                    event: ModuleEvent::Command("ALIGNEDIT".into()),
                })],
            }],
        }
    }
}

impl CadModule for AlignEditModule {
    fn id(&self) -> &'static str {
        "com.beebeesix.ocs-plugin-alignedit"
    }

    fn title(&self) -> &'static str {
        "Alignment Editor"
    }

    fn ribbon_groups(&self) -> &[RibbonGroup] {
        &self.groups
    }
}

// ── Local TCP JSON-RPC Bridge for PySide6 GUI ────────────────────────────────

#[derive(Debug, Deserialize)]
struct IpcRequest {
    tag: String,
    #[serde(default)]
    payload: Value,
}

#[derive(Debug, Serialize)]
struct IpcResponse {
    ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    data: Option<Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    error: Option<String>,
}

static IPC_PORT: OnceLock<u16> = OnceLock::new();
static HOST_SENDER: Mutex<Option<Box<dyn PluginRequestSender>>> = Mutex::new(None);
static NEXT_REQ_ID: AtomicU64 = AtomicU64::new(1);

fn ensure_ipc_server() -> Result<u16, String> {
    if let Some(&port) = IPC_PORT.get() {
        return Ok(port);
    }
    let listener =
        TcpListener::bind("127.0.0.1:0").map_err(|e| format!("Failed to bind IPC socket: {e}"))?;
    let port = listener
        .local_addr()
        .map_err(|e| format!("Failed to read IPC port: {e}"))?
        .port();

    thread::spawn(move || {
        for stream in listener.incoming().flatten() {
            thread::spawn(move || handle_python_client(stream));
        }
    });

    let _ = IPC_PORT.set(port);
    Ok(port)
}

fn handle_python_client(mut stream: TcpStream) {
    let Ok(cloned) = stream.try_clone() else {
        return;
    };
    let mut reader = BufReader::new(cloned);
    let mut line = String::new();
    if reader.read_line(&mut line).unwrap_or(0) == 0 {
        return;
    }

    let req: IpcRequest = match serde_json::from_str(line.trim()) {
        Ok(r) => r,
        Err(e) => {
            let err = IpcResponse {
                ok: false,
                data: None,
                error: Some(format!("Invalid JSON request: {e}")),
            };
            let _ = writeln!(stream, "{}", serde_json::to_string(&err).unwrap_or_default());
            return;
        }
    };

    let resp = match dispatch_to_ocs(&req) {
        Ok(data) => IpcResponse {
            ok: true,
            data: Some(data),
            error: None,
        },
        Err(error) => IpcResponse {
            ok: false,
            data: None,
            error: Some(error),
        },
    };

    if let Ok(encoded) = serde_json::to_string(&resp) {
        let _ = writeln!(stream, "{encoded}");
        let _ = stream.flush();
    }
}
fn acquire_read_grant() -> Result<String, String> {
    let res = invoke_host_op(
        "entity.read_grant@1",
        json!({
            "requested_rows": 500_000,
            "requested_bytes": 32 * 1024 * 1024,
            "window_ms": 600_000
        }),
    )?;
    res.get("grant_id")
        .and_then(Value::as_str)
        .map(String::from)
        .ok_or_else(|| format!("entity.read_grant@1 returned no grant_id: {res}"))
}

fn invoke_host_op(op_id: &str, args: Value) -> Result<Value, String> {
    let guard = HOST_SENDER
        .lock()
        .map_err(|_| "HOST_SENDER lock poisoned".to_string())?;
    let sender = guard
        .as_ref()
        .ok_or_else(|| "OCS PluginRequestSender not initialized yet".to_string())?;

    let req_id = NEXT_REQ_ID.fetch_add(1, Ordering::Relaxed);
    let op_req = OpRequest::new(req_id, op_id, 1, args.to_string());

    match sender
        .request(PluginRequest::OpInvoke {
            request: Box::new(op_req),
        })
        .map_err(|e| e.to_string())?
    {
        PluginResponse::OpResult(response) => {
            if let Some(first) = response.results.first() {
                match &first.outcome {
                    OpItemOutcome::Applied { summary_json } => {
                        let val: Value =
                            serde_json::from_str(summary_json).unwrap_or(Value::Null);
                        Ok(val)
                    }
                    OpItemOutcome::Rejected { code, message, .. } => {
                        Err(format!("{code}: {message}"))
                    }
                }
            } else {
                Err(format!("Op '{op_id}' returned no results"))
            }
        }
        PluginResponse::Error(e) => Err(e),
        other => Err(format!("Unexpected host response for '{op_id}': {other:?}")),
    }
}

fn query_entities_via_sender(query: Value) -> Result<Vec<EntityType>, String> {
    let guard = HOST_SENDER
        .lock()
        .map_err(|_| "HOST_SENDER lock poisoned".to_string())?;
    let sender = guard
        .as_ref()
        .ok_or_else(|| "OCS PluginRequestSender not initialized yet".to_string())?;

    match sender
        .request(PluginRequest::QueryEntities {
            query: query.to_string(),
        })
        .map_err(|e| e.to_string())?
    {
        PluginResponse::EntityPage(res) => res.map(|page| page.entities),
        PluginResponse::Error(e) => Err(e),
        other => Err(format!("Unexpected QueryEntities response: {other:?}")),
    }
}

fn build_pis_from_geometry_points(pts_val: &Value, elems_val: &Value) -> Vec<Value> {
    let mut pis = Vec::new();
    let Some(rows) = pts_val.get("rows").and_then(Value::as_array) else {
        return pis;
    };

    let mut arc_radii: Vec<f64> = Vec::new();
    if let Some(erows) = elems_val.get("rows").and_then(Value::as_array) {
        for er in erows {
            if let Some(arc) = er.pointer("/kind/FixedArc").or_else(|| er.pointer("/kind/Arc")) {
                if let Some(r) = arc.get("radius").and_then(Value::as_f64) {
                    arc_radii.push(r.abs());
                }
            }
        }
    }

    let mut curve_idx = 0usize;
    for row in rows {
        let name = row.get("name").and_then(Value::as_str).unwrap_or("");
        if matches!(name, "BP" | "PI" | "EP") {
            let x = row.pointer("/point/x").and_then(Value::as_f64).unwrap_or(0.0);
            let y = row.pointer("/point/y").and_then(Value::as_f64).unwrap_or(0.0);
            let mut r = 0.0;
            if name == "PI" && curve_idx < arc_radii.len() {
                r = arc_radii[curve_idx];
                curve_idx += 1;
            }
            pis.push(json!({
                "x": x,
                "y": y,
                "radius": r,
                "spiral_in": 0.0,
                "spiral_out": 0.0,
            }));
        }
    }
    pis
}

fn dispatch_to_ocs(req: &IpcRequest) -> Result<Value, String> {
    match req.tag.as_str() {
        "LOAD" => {
            let mut out = json!({});
            let grant_id = acquire_read_grant()?;
            out["grant_id"] = json!(grant_id);

            let list_val = invoke_host_op(
                "entity.list@1",
                json!({ "kind": "alignment", "grant_id": grant_id }),
            )?;
            out["alignment_list"] = list_val.clone();

            let first_handle = list_val
                .get("objects")
                .and_then(Value::as_array)
                .and_then(|arr| arr.first())
                .and_then(|obj| obj.get("ref").and_then(Value::as_str))
                .map(String::from);

            if let Some(h) = first_handle {
                out["alignment_handle"] = json!(h);

                let got = invoke_host_op(
                    "entity.get@1",
                    json!({
                        "handle": h,
                        "grant_id": grant_id,
                        "paths": ["/civil/start_station", "/civil/newest_profile"]
                    }),
                )
                .unwrap_or(Value::Null);
                let start_sta = got
                    .pointer("/values/~1civil~1start_station")
                    .and_then(Value::as_f64)
                    .unwrap_or(0.0);

                let pts = invoke_host_op(
                    "entity.page@1",
                    json!({
                        "handle": h,
                        "collection": "/civil/geometry_points",
                        "grant_id": grant_id,
                        "range": { "limit": 200 }
                    }),
                )
                .unwrap_or(Value::Null);

                let elems = invoke_host_op(
                    "entity.page@1",
                    json!({
                        "handle": h,
                        "collection": "/civil/elements",
                        "grant_id": grant_id,
                        "range": { "limit": 200 }
                    }),
                )
                .unwrap_or(Value::Null);

                let pis = build_pis_from_geometry_points(&pts, &elems);
                if pis.len() >= 2 {
                    out["civil_alignment"] = json!({
                        "ok": true,
                        "name": format!("Alignment-{h}"),
                        "start_station": start_sta,
                        "pis": pis,
                    });
                }
                out["geometry_points"] = pts;
                out["elements"] = elems;
            }

            if let Ok(entities) = query_entities_via_sender(json!({ "limit": 5000 })) {
                let mut polys = Vec::new();
                for ent in &entities {
                    let handle_hex = format!("{:X}", ent.common().handle.value());
                    match ent {
                        EntityType::LwPolyline(pl) => {
                            let verts: Vec<[f64; 2]> = pl
                                .vertices
                                .iter()
                                .map(|v| [v.location.x, v.location.y])
                                .collect();
                            if verts.len() >= 2 {
                                polys.push(json!({ "handle": handle_hex, "vertices": verts }));
                            }
                        }
                        EntityType::Polyline2D(pl) => {
                            let verts: Vec<[f64; 2]> = pl
                                .vertices
                                .iter()
                                .map(|v| [v.location.x, v.location.y])
                                .collect();
                            if verts.len() >= 2 {
                                polys.push(json!({ "handle": handle_hex, "vertices": verts }));
                            }
                        }
                        EntityType::Polyline3D(pl) => {
                            let verts: Vec<[f64; 2]> = pl
                                .vertices
                                .iter()
                                .map(|v| [v.position.x, v.position.y])
                                .collect();
                            if verts.len() >= 2 {
                                polys.push(json!({ "handle": handle_hex, "vertices": verts }));
                            }
                        }
                        _ => {}
                    }
                }
                out["type_Polyline"] = json!({ "entities": polys });
            }

            Ok(out)
        }
        "SURFACES" => {
            let mut arch_surfaces = Vec::new();
            let mut faces_3d = Vec::new();

            if let Ok(entities) = query_entities_via_sender(json!({ "limit": 10000 })) {
                for ent in &entities {
                    let handle_hex = format!("{:X}", ent.common().handle.value());
                    match ent {
                        EntityType::Extended(ext) => {
                            if let ocs_plugin_api::host::document::entities::ExtendedEntityData::Arch(a) = &ext.data {
                                if matches!(
                                    a.dxf_name.as_str(),
                                    "AECC_TIN_SURFACE"
                                        | "AECC_GRID_SURFACE"
                                        | "AECC_TIN_VOLUME_SURFACE"
                                        | "AECC_GRID_VOLUME_SURFACE"
                                ) {
                                    if let Some(tin) = a.tin_surface() {
                                        let mut pts: Vec<[f64; 3]> = Vec::new();
                                        let mut tris: Vec<[usize; 3]> = Vec::new();
                                        for tri in tin.visible_triangles() {
                                            let base = pts.len();
                                            pts.push([tri[0].x, tri[0].y, tri[0].z]);
                                            pts.push([tri[1].x, tri[1].y, tri[1].z]);
                                            pts.push([tri[2].x, tri[2].y, tri[2].z]);
                                            tris.push([base, base + 1, base + 2]);
                                        }
                                        let name = a
                                            .surface_name()
                                            .unwrap_or_else(|| format!("TIN-{handle_hex}"));
                                        arch_surfaces.push(json!({
                                            "handle": handle_hex,
                                            "name": name,
                                            "arch": { "dxf_name": a.dxf_name },
                                            "mesh": {
                                                "ok": true,
                                                "pts": pts,
                                                "tris": tris,
                                            }
                                        }));
                                    }
                                }
                            }
                        }
                        EntityType::Face3D(f) => {
                            let pts = vec![
                                [f.first_corner.x, f.first_corner.y, f.first_corner.z],
                                [f.second_corner.x, f.second_corner.y, f.second_corner.z],
                                [f.third_corner.x, f.third_corner.y, f.third_corner.z],
                                [f.fourth_corner.x, f.fourth_corner.y, f.fourth_corner.z],
                            ];
                            faces_3d.push(json!({
                                "handle": handle_hex,
                                "layer": ent.common().layer,
                                "points": pts,
                            }));
                        }
                        _ => {}
                    }
                }
            }

            Ok(json!({
                "type_3DFace": { "entities": faces_3d },
                "arch_surfaces": arch_surfaces,
            }))
        }

        "WRITE_CONTOURS" => {
            let contours = req
                .payload
                .get("contours")
                .and_then(Value::as_array)
                .ok_or_else(|| "Missing 'contours' array in payload".to_string())?;

            let guard = HOST_SENDER
                .lock()
                .map_err(|_| "HOST_SENDER lock poisoned".to_string())?;
            let sender = guard
                .as_ref()
                .ok_or_else(|| "OCS PluginRequestSender not initialized yet".to_string())?;

            use ocs_plugin_api::host::CommandRequest;

            let run_cmd = |line: String| -> Result<(), String> {
                match sender
                    .request(PluginRequest::RunCommand {
                        request: CommandRequest::RunQuiet { line },
                    })
                    .map_err(|e| e.to_string())?
                {
                    PluginResponse::CommandResult(res) => match res {
                        Ok(outcome) => {
                            if let Some(err) = outcome.error {
                                Err(err)
                            } else {
                                Ok(())
                            }
                        }
                        Err(e) => Err(e),
                    },
                    PluginResponse::Error(e) => Err(e),
                    other => Err(format!("Unexpected command response: {other:?}")),
                }
            };

            let mut active_layer = String::new();
            let mut created = 0usize;

            for c in contours {
                let elev = c.get("elevation").and_then(Value::as_f64).unwrap_or(0.0);
                let is_major = c.get("major").and_then(Value::as_bool).unwrap_or(false);
                let layer = c
                    .get("layer")
                    .and_then(Value::as_str)
                    .unwrap_or(if is_major { "C-TOPO-MAJR" } else { "C-TOPO-MINR" });
                let closed = c.get("closed").and_then(Value::as_bool).unwrap_or(false);
                let pts = c
                    .get("points")
                    .and_then(Value::as_array)
                    .cloned()
                    .unwrap_or_default();

                if matches!(pts.len(), 0 | 1) {
                    continue;
                }

                // Switch / create layer only when it changes
                if active_layer != layer {
                    let color = if is_major { 1 } else { 8 };
                    let _ = run_cmd(format!("-LAYER M \"{layer}\" C {color} \"{layer}\""));
                    active_layer = layer.to_string();
                }

                // Feed x,y,z on the first vertex so PLINE sets the LwPolyline elevation to `elev`
                let mut pline_cmd = String::from("PLINE");
                for (i, p) in pts.iter().enumerate() {
                    if let (Some(x), Some(y)) = (
                        p.get(0).and_then(Value::as_f64),
                        p.get(1).and_then(Value::as_f64),
                    ) {
                        if i == 0 {
                            pline_cmd.push_str(&format!(" {x:.4},{y:.4},{elev:.4}"));
                        } else {
                            pline_cmd.push_str(&format!(" {x:.4},{y:.4}"));
                        }
                    }
                }
                if closed {
                    pline_cmd.push_str(" C");
                }

                run_cmd(pline_cmd)?;
                created += 1;
            }

            Ok(json!({ "created": created }))
        }


        "PUSH" => {
            let pis = req
                .payload
                .get("horizontal_pis")
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_default();
            let pvis = req
                .payload
                .get("vertical_pvis")
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_default();

            let mapped_pis: Vec<Value> = pis
                .iter()
                .map(|p| {
                    json!({
                        "x": p.get("easting").and_then(Value::as_f64).unwrap_or(0.0),
                        "y": p.get("northing").and_then(Value::as_f64).unwrap_or(0.0),
                        "radius": p.get("radius").and_then(Value::as_f64).unwrap_or(0.0),
                        "spiral_in": p.get("spiral_in").and_then(Value::as_f64).unwrap_or(0.0),
                        "spiral_out": p.get("spiral_out").and_then(Value::as_f64).unwrap_or(0.0),
                    })
                })
                .collect();

            let mut write_args = json!({ "pis": mapped_pis });
            if pvis.len() >= 2 {
                let mapped_pvis: Vec<Value> = pvis
                    .iter()
                    .map(|v| {
                        json!({
                            "station": v.get("station").and_then(Value::as_f64).unwrap_or(0.0),
                            "elevation": v.get("elevation").and_then(Value::as_f64).unwrap_or(0.0),
                            "curve_length": v.get("curve_length").and_then(Value::as_f64).unwrap_or(0.0),
                        })
                    })
                    .collect();
                write_args["pvis"] = Value::Array(mapped_pvis);
            }
            if let Some(name) = req.payload.get("name").and_then(Value::as_str) {
                write_args["name"] = json!(name);
            }

            let resp = invoke_host_op("civil_alignment_write", write_args)?;
            Ok(json!({ "response": resp }))
        }

        other => Err(format!("Unknown IPC tag: {other}")),
    }
}

fn find_anaconda_python() -> Option<PathBuf> {
    if let Some(p) = std::env::var_os("OCS_ALIGNEDIT_PYTHON") {
        let pb = PathBuf::from(p);
        if pb.is_file() {
            return Some(pb);
        }
    }

    let mut roots: Vec<PathBuf> = Vec::new();
    for env_key in ["CONDA_PREFIX", "ANACONDA_HOME", "MINICONDA_HOME"] {
        if let Some(val) = std::env::var_os(env_key) {
            roots.push(PathBuf::from(val));
        }
    }
    if let Some(profile) = std::env::var_os("USERPROFILE") {
        let home = PathBuf::from(profile);
        roots.push(home.join("anaconda3"));
        roots.push(home.join("miniconda3"));
    }
    if let Some(local) = std::env::var_os("LOCALAPPDATA") {
        let base = PathBuf::from(local);
        roots.push(base.join("anaconda3"));
        roots.push(base.join("miniconda3"));
    }
    roots.push(PathBuf::from(r"C:\ProgramData\anaconda3"));
    roots.push(PathBuf::from(r"C:\ProgramData\miniconda3"));
    roots.push(PathBuf::from(r"C:\anaconda3"));

    for root in roots {
        for exe in ["python.exe", "pythonw.exe"] {
            let candidate = root.join(exe);
            if candidate.is_file() {
                return Some(candidate);
            }
        }
    }
    None
}

pub struct AlignEditPlugin {
    child: Mutex<Option<std::process::Child>>,
}

impl AlignEditPlugin {
    pub fn new() -> Self {
        Self {
            child: Mutex::new(None),
        }
    }

    fn plugin_dir() -> PathBuf {
        if let Some(dll) = std::env::var_os("OCS_PLUGIN_CDYLIB_PATH") {
            let p = PathBuf::from(dll);
            if let Some(dir) = p.parent() {
                return dir.to_path_buf();
            }
        }
        std::env::current_dir().unwrap_or_else(|_| PathBuf::from("."))
    }
}

impl Drop for AlignEditPlugin {
    fn drop(&mut self) {
        if let Ok(mut guard) = self.child.lock() {
            if let Some(mut proc) = guard.take() {
                let _ = proc.kill();
            }
        }
    }
}

impl BuiltinPlugin for AlignEditPlugin {
    fn manifest(&self) -> &'static PluginManifest {
        &MANIFEST
    }

    fn ribbon(&self) -> Box<dyn CadModule> {
        Box::new(AlignEditModule::new())
    }

    fn on_load(&mut self, host: &mut dyn HostApi) {
        if let Ok(mut guard) = HOST_SENDER.lock() {
            *guard = host.plugin_request_sender();
        }
    }

    fn dispatch(&self, host: &mut dyn HostApi, cmd: &str) -> bool {
        if !cmd.eq_ignore_ascii_case("ALIGNEDIT") {
            return false;
        }

        if let Ok(mut guard) = HOST_SENDER.lock() {
            *guard = host.plugin_request_sender();
        }

        let port = match ensure_ipc_server() {
            Ok(p) => p,
            Err(e) => {
                host.push_error(&format!("[AlignEdit] {e}"));
                return true;
            }
        };

        let Some(python_exe) = find_anaconda_python() else {
            host.push_error(
                "[AlignEdit] Anaconda Python not found. Set OCS_ALIGNEDIT_PYTHON to your python.exe path.",
            );
            return true;
        };

        let script = Self::plugin_dir().join("align_editor.py");
        let mut cmd_proc = Command::new(&python_exe);
        cmd_proc
            .arg(&script)
            .arg("--ipc-port")
            .arg(port.to_string());

        if let Some(conda_root) = python_exe.parent() {
            let old_path = std::env::var_os("PATH").unwrap_or_default();
            let mut paths = vec![
                conda_root.to_path_buf(),
                conda_root.join("Library").join("mingw-w64").join("bin"),
                conda_root.join("Library").join("usr").join("bin"),
                conda_root.join("Library").join("bin"),
                conda_root.join("Scripts"),
            ];
            paths.extend(std::env::split_paths(&old_path));
            if let Ok(joined) = std::env::join_paths(paths) {
                cmd_proc.env("PATH", joined);
            }
        }

        match cmd_proc.spawn() {
            Ok(proc) => {
                if let Ok(mut guard) = self.child.lock() {
                    if let Some(mut prev) = guard.take() {
                        let _ = prev.kill();
                    }
                    *guard = Some(proc);
                }
                host.push_info(&format!(
                    "Opened Alignment & Profile Editor ({}, IPC port {port}).",
                    python_exe.display()
                ));
            }
            Err(e) => {
                host.push_error(&format!(
                    "[AlignEdit] Failed to launch {}: {e}",
                    script.display()
                ));
            }
        }
        true
    }
}

export_plugin!(AlignEditPlugin::new());
