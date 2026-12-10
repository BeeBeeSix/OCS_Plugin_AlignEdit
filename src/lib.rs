use std::io::{BufRead, BufReader, Write};
use std::net::{TcpListener, TcpStream};
use std::path::PathBuf;
use std::process::Command;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex, OnceLock};
use std::thread;

use ocs_plugin_api::export_plugin;
use ocs_plugin_api::host::{
    document::EntityType, BuiltinPlugin, HostApi, PluginRequestSender,
};
use ocs_plugin_api::ipc::protocol::{PluginRequest, PluginResponse};
use ocs_plugin_api::manifest::{ApiVersion, PluginManifest};
use ocs_plugin_api::ops::{OpItemOutcome, OpRequest};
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
static HOST_SENDER: OnceLock<Arc<Box<dyn PluginRequestSender>>> = OnceLock::new();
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
fn invoke_host_op(op_id: &str, args: Value) -> Result<Value, String> {
    let sender = HOST_SENDER
        .get()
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
                    OpItemOutcome::Rejected { message, .. } => Err(message.clone()),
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
    let sender = HOST_SENDER
        .get()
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

fn dispatch_to_ocs(req: &IpcRequest) -> Result<Value, String> {
    match req.tag.as_str() {
        "LOAD" => {
            let entities = query_entities_via_sender(json!({ "limit": 5000 }))?;
            let mut out = json!({});

            for ent in &entities {
                let handle_hex = format!("{:X}", ent.common().handle.value());
                if let Ok(ca) = invoke_host_op("civil_alignment", json!({ "handle": handle_hex }))
                {
                    if ca.get("ok").and_then(Value::as_bool) == Some(true) {
                        out["alignment_handle"] = json!(handle_hex);
                        if let Some(ph) = ca.pointer("/profile/handle").and_then(Value::as_str) {
                            out["profile_handle"] = json!(ph);
                        }
                        out["civil_alignment"] = ca;
                        break;
                    }
                }
            }

            if out.get("civil_alignment").is_none() {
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
                        _ => {}
                    }
                }
                out["type_Polyline"] = json!({ "entities": polys });
            }

            Ok(out)
        }

        "SURFACES" => {
            let entities = query_entities_via_sender(json!({ "limit": 10000 }))?;
            let mut arch_surfaces = Vec::new();
            let mut faces_3d = Vec::new();

            for ent in &entities {
                let handle_hex = format!("{:X}", ent.common().handle.value());
                match ent {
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
                    _ => {
                        if let Ok(mesh) =
                            invoke_host_op("civil_surface_mesh", json!({ "handle": handle_hex }))
                        {
                            if mesh.get("ok").and_then(Value::as_bool) == Some(true) {
                                arch_surfaces.push(json!({
                                    "handle": handle_hex,
                                    "arch": { "dxf_name": "AECC_TIN_SURFACE" },
                                    "mesh": mesh,
                                }));
                            }
                        }
                    }
                }
            }

            Ok(json!({
                "type_3DFace": { "entities": faces_3d },
                "arch_surfaces": arch_surfaces,
            }))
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

// ── Anaconda Python Discovery & BuiltinPlugin ────────────────────────────────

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
        if let Some(sender) = host.plugin_request_sender() {
            let _ = HOST_SENDER.set(Arc::new(sender));
        }
    }

    fn dispatch(&self, host: &mut dyn HostApi, cmd: &str) -> bool {
        if !cmd.eq_ignore_ascii_case("ALIGNEDIT") {
            return false;
        }

        if HOST_SENDER.get().is_none() {
            if let Some(sender) = host.plugin_request_sender() {
                let _ = HOST_SENDER.set(Arc::new(sender));
            }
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
