#!/usr/bin/env python3
"""
Apply_All_Civil_Plugin_Support.py — complete, idempotent host patch for Open CAD Studio
enabling `entity.create@1` and `entity.delete@1` on `alignment` and `profile` kinds.

Run from the root of MyOpenCADStudio:
    python Apply_All_Civil_Plugin_Support.py --check
    python Apply_All_Civil_Plugin_Support.py
"""
import os
import sys

CHECK = "--check" in sys.argv
report = []

WRITES_HELPERS = """
/// Validates `/civil/name` (optional text) and `/civil/pis` (required array of
/// `{x, y, radius?, spiral_in?, spiral_out?}`) for `kind: "alignment"`.
fn alignment_args(
    errors: &mut Vec<OpFieldError>,
    served: &[(&str, &Value)],
    document: &document::Document,
) -> CreateArgs {
    use document::classes::civil as c3d;
    use document::types::Vector2;

    let mut custom_name: Option<String> = None;
    let mut raw_pis: Option<&Vec<Value>> = None;

    for (path, value) in served {
        match *path {
            "/civil/name" => match value.as_str() {
                Some(t) if !t.trim().is_empty() => custom_name = Some(t.trim().to_owned()),
                Some(_) => errors.push(field_error(path, "InvalidValue", "name must not be empty")),
                None => errors.push(field_error(path, "InvalidValue", "name must be text")),
            },
            "/civil/pis" => match value.as_array() {
                Some(arr) if arr.len() >= 2 => raw_pis = Some(arr),
                Some(_) => errors.push(field_error(
                    path,
                    "InvalidValue",
                    "pis must contain two or more vertices",
                )),
                None => errors.push(field_error(path, "InvalidValue", "pis must be an array")),
            },
            _ => unreachable!("unlisted alignment field {path}"),
        }
    }

    let mut points: Vec<Vector2> = Vec::new();
    let mut curves: Vec<c3d::VertexCurve> = Vec::new();

    if let Some(pis) = raw_pis {
        let finite = |v: &Value, k: &str| v.get(k).and_then(Value::as_f64).filter(|x| x.is_finite());
        for (n, p) in pis.iter().enumerate() {
            let (Some(x), Some(y)) = (finite(p, "x"), finite(p, "y")) else {
                errors.push(field_error(
                    "/civil/pis",
                    "InvalidValue",
                    &format!("pis[{n}] needs finite x and y"),
                ));
                continue;
            };
            if let Some(prev) = points.last() {
                if 1e-6 > (x - prev.x).hypot(y - prev.y) {
                    errors.push(field_error(
                        "/civil/pis",
                        "InvalidValue",
                        &format!("pis[{n}] coincides with the previous vertex"),
                    ));
                    continue;
                }
            }
            points.push(Vector2::new(x, y));
            if n > 0 && n + 1 != pis.len() {
                let radius = finite(p, "radius").unwrap_or(0.0);
                let spiral_in = finite(p, "spiral_in").unwrap_or(0.0);
                let spiral_out = finite(p, "spiral_out").unwrap_or(0.0);
                if 0.0 > radius || 0.0 > spiral_in || 0.0 > spiral_out {
                    errors.push(field_error(
                        "/civil/pis",
                        "InvalidValue",
                        &format!("pis[{n}]: radius and spirals must not be negative"),
                    ));
                    continue;
                }
                curves.push(if 0.0 >= radius {
                    c3d::VertexCurve::None
                } else if 0.0 >= spiral_in && 0.0 >= spiral_out {
                    c3d::VertexCurve::Arc(radius)
                } else {
                    c3d::VertexCurve::SpiralCurveSpiral {
                        spiral_in,
                        radius,
                        spiral_out,
                    }
                });
            }
        }
    } else if !errors.iter().any(|e| e.path == "/civil/pis") {
        errors.push(field_error(
            "/civil/pis",
            "MissingField",
            "an alignment needs /civil/pis with two or more vertices",
        ));
    }

    let name = custom_name.unwrap_or_else(|| {
        crate::app::civil::next_name(document, "AECC_ALIGNMENT", "Alignment")
    });
    CreateArgs::Alignment { name, points, curves }
}
/// Validates `/civil/alignment` (required parent AECC_ALIGNMENT handle hex),
/// `/civil/pvis` (required array of `{station, elevation, curve_length?}`),
/// and `/civil/name` (optional text) for `kind: "profile"`.
fn profile_args(
    errors: &mut Vec<OpFieldError>,
    served: &[(&str, &Value)],
    document: &document::Document,
) -> CreateArgs {
    use document::classes::civil as c3d;
    use document::types::Vector2;

    let mut custom_name: Option<String> = None;
    let mut parent_handle: Option<Handle> = None;
    let mut raw_pvis: Option<&Vec<Value>> = None;

    for (path, value) in served {
        match *path {
            "/civil/name" => match value.as_str() {
                Some(t) if !t.trim().is_empty() => custom_name = Some(t.trim().to_owned()),
                Some(_) => errors.push(field_error(path, "InvalidValue", "name must not be empty")),
                None => errors.push(field_error(path, "InvalidValue", "name must be text")),
            },
            "/civil/alignment" => match value.as_str() {
                Some(hex) => {
                    let clean = hex.trim().trim_start_matches("0x").trim_start_matches("0X");
                    match u64::from_str_radix(clean, 16).ok().filter(|&v| v != 0) {
                        Some(raw) => {
                            let h = Handle::new(raw);
                            let is_align = matches!(
                                document.get_entity(h),
                                Some(document::EntityType::Extended(x))
                                    if matches!(&x.data, document::entities::ExtendedEntityData::Arch(a) if a.dxf_name == "AECC_ALIGNMENT")
                            );
                            if is_align {
                                parent_handle = Some(h);
                            } else {
                                errors.push(field_error(
                                    path,
                                    "UnknownEntity",
                                    &format!("handle {hex:?} is not an AECC_ALIGNMENT in this drawing"),
                                ));
                            }
                        }
                        None => errors.push(field_error(
                            path,
                            "InvalidValue",
                            "alignment must be a hexadecimal entity handle",
                        )),
                    }
                }
                None => errors.push(field_error(
                    path,
                    "InvalidValue",
                    "alignment must be a hexadecimal handle string",
                )),
            },
            "/civil/pvis" => match value.as_array() {
                Some(arr) if arr.len() >= 2 => raw_pvis = Some(arr),
                Some(_) => errors.push(field_error(
                    path,
                    "InvalidValue",
                    "pvis must contain two or more stations",
                )),
                None => errors.push(field_error(path, "InvalidValue", "pvis must be an array")),
            },
            _ => unreachable!("unlisted profile field {path}"),
        }
    }

    if parent_handle.is_none() && !errors.iter().any(|e| e.path == "/civil/alignment") {
        errors.push(field_error(
            "/civil/alignment",
            "MissingField",
            "a profile needs /civil/alignment naming its parent alignment handle",
        ));
    }

    let mut pvis: Vec<Vector2> = Vec::new();
    let mut lengths: Vec<f64> = Vec::new();

    if let Some(list) = raw_pvis {
        let finite = |v: &Value, k: &str| v.get(k).and_then(Value::as_f64).filter(|x| x.is_finite());
        for (n, v) in list.iter().enumerate() {
            let (Some(s), Some(z)) = (finite(v, "station"), finite(v, "elevation")) else {
                errors.push(field_error(
                    "/civil/pvis",
                    "InvalidValue",
                    &format!("pvis[{n}] needs finite station and elevation"),
                ));
                continue;
            };
            let len = finite(v, "curve_length").unwrap_or(0.0);
            if 0.0 > len {
                errors.push(field_error(
                    "/civil/pvis",
                    "InvalidValue",
                    &format!("pvis[{n}]: curve_length must not be negative"),
                ));
                continue;
            }
            if let Some(prev) = pvis.last() {
                if prev.x >= s {
                    errors.push(field_error(
                        "/civil/pvis",
                        "InvalidValue",
                        &format!("pvis[{n}] station must strictly increase"),
                    ));
                    continue;
                }
            }
            pvis.push(Vector2::new(s, z));
            lengths.push(len);
        }

        if pvis.len() >= 3 {
            let last = pvis.len() - 1;
            for n in 1..last {
                let half = lengths[n] / 2.0;
                let used_before = if n >= 2 { lengths[n - 1] / 2.0 } else { 0.0 };
                let used_after = if last > n + 1 { lengths[n + 1] / 2.0 } else { 0.0 };
                if half + used_before > pvis[n].x - pvis[n - 1].x + 1e-9
                    || half + used_after > pvis[n + 1].x - pvis[n].x + 1e-9
                {
                    errors.push(field_error(
                        "/civil/pvis",
                        "InvalidValue",
                        &format!(
                            "pvis[{n}]: curve length {:.3} does not fit between its neighbours",
                            lengths[n]
                        ),
                    ));
                }
            }
        }
    } else if !errors.iter().any(|e| e.path == "/civil/pvis") {
        errors.push(field_error(
            "/civil/pvis",
            "MissingField",
            "a profile needs /civil/pvis with two or more stations",
        ));
    }

    let pcurves: Vec<c3d::VerticalCurve> = if pvis.len() >= 2 {
        (1..pvis.len() - 1)
            .map(|n| {
                if lengths[n] > 0.0 {
                    c3d::VerticalCurve::Parabola(lengths[n])
                } else {
                    c3d::VerticalCurve::None
                }
            })
            .collect()
    } else {
        Vec::new()
    };

    let name = custom_name.unwrap_or_else(|| {
        crate::app::civil::next_name(document, "AECC_PROFILE", "Profile")
    });
    CreateArgs::Profile {
        alignment: parent_handle.unwrap_or_else(|| Handle::new(0)),
        name,
        pvis,
        pcurves,
    }
}
"""
def path(*cands):
    for c in cands:
        if os.path.exists(c):
            return c
    raise SystemExit("Not found (run from MyOpenCADStudio root): " + " | ".join(cands))

def read(p):
    with open(p, "r", encoding="utf-8", newline="") as f:
        t = f.read()
    return t, ("\r\n" if "\r\n" in t else "\n")

def conv(text, eol):
    return text.replace("\r\n", "\n").replace("\n", eol)

def write(p, t):
    if not CHECK:
        with open(p, "w", encoding="utf-8", newline="") as f:
            f.write(t)

def replace_once(p, label, present, old, new):
    t, eol = read(p)
    present, old, new = conv(present, eol), conv(old, eol), conv(new, eol)
    if present in t:
        report.append(("skip (already there)", p, label))
        return
    if old not in t:
        report.append(("**FAILED** anchor not found", p, label))
        return
    write(p, t.replace(old, new, 1))
    report.append(("applied", p, label))

CIVIL   = path("src/app/civil.rs")
KINDS   = path("src/app/plugin/kinds.rs")
WRITES  = path("src/app/plugin/writes.rs")
UPDATES = path("src/app/plugin/updates.rs")

# 1. src/app/civil.rs — expose next_name to crate::app
replace_once(
    CIVIL,
    "next_name visible",
    "pub(in crate::app) fn next_name(document",
    "fn next_name(document",
    "pub(in crate::app) fn next_name(document",
)

# 2. src/app/plugin/kinds.rs — mark alignment & profile writable + register create params
OLD_KINDS_ALIGN = """    CivilKind {
        id: "alignment",
        dxf_name: "AECC_ALIGNMENT",
        collection: "entities",
        root_type: "EntityType",
        record_roots: ENTITY_RECORD_ROOTS,
        writable: false,
        civil: &[
            CivilParam {
                path: "/civil/start_station","""

NEW_KINDS_ALIGN = """    CivilKind {
        id: "alignment",
        dxf_name: "AECC_ALIGNMENT",
        collection: "entities",
        root_type: "EntityType",
        record_roots: ENTITY_RECORD_ROOTS,
        writable: true,
        civil: &[
            CivilParam {
                path: "/civil/name",
                kind: "String",
                sequence: false,
                writable: true,
                meaning: "The alignment's name in its record.",
            },
            CivilParam {
                path: "/civil/pis",
                kind: "AlignmentPI",
                sequence: true,
                writable: true,
                meaning: "Ordered PI vertices {x, y, radius?, spiral_in?, spiral_out?} for entity.create@1.",
            },
            CivilParam {
                path: "/civil/start_station","""

replace_once(KINDS, "alignment kind writable + params", 'path: "/civil/pis",', OLD_KINDS_ALIGN, NEW_KINDS_ALIGN)

OLD_KINDS_PROF = """    CivilKind {
        id: "profile",
        dxf_name: "AECC_PROFILE",
        collection: "entities",
        root_type: "EntityType",
        record_roots: ENTITY_RECORD_ROOTS,
        writable: false,
        // No decoded parameters in the first version.
        civil: &[],
        element_at_point: no_element_at_point,
    },"""

NEW_KINDS_PROF = """    CivilKind {
        id: "profile",
        dxf_name: "AECC_PROFILE",
        collection: "entities",
        root_type: "EntityType",
        record_roots: ENTITY_RECORD_ROOTS,
        writable: true,
        civil: &[
            CivilParam {
                path: "/civil/name",
                kind: "String",
                sequence: false,
                writable: true,
                meaning: "The profile's name in its record.",
            },
            CivilParam {
                path: "/civil/alignment",
                kind: "String",
                sequence: false,
                writable: true,
                meaning: "Hexadecimal handle of the parent AECC_ALIGNMENT.",
            },
            CivilParam {
                path: "/civil/pvis",
                kind: "ProfilePVI",
                sequence: true,
                writable: true,
                meaning: "Ordered PVI vertices {station, elevation, curve_length?} for entity.create@1.",
            },
        ],
        element_at_point: no_element_at_point,
    },"""

replace_once(KINDS, "profile kind writable + params", 'path: "/civil/pvis",', OLD_KINDS_PROF, NEW_KINDS_PROF)

replace_once(
    KINDS,
    "kinds.rs test writable match",
    'matches!(kind.id, "alignment" | "profile" | "cogo_point" | "point_group" | "tin_surface")',
    'matches!(kind.id, "cogo_point" | "point_group" | "tin_surface")',
    'matches!(kind.id, "alignment" | "profile" | "cogo_point" | "point_group" | "tin_surface")',
)
replace_once(
    KINDS,
    "kinds.rs test writable_of alignment/profile",
    'assert_eq!(writable_of("alignment"), vec!["/civil/name", "/civil/pis"]);',
    'assert!(writable_of("alignment").is_empty());\n        assert!(writable_of("profile").is_empty());',
    'assert_eq!(writable_of("alignment"), vec!["/civil/name", "/civil/pis"]);\n        assert_eq!(writable_of("profile"), vec!["/civil/name", "/civil/alignment", "/civil/pvis"]);',
)
replace_once(
    KINDS,
    "kinds.rs test paths(profile)",
    'assert_eq!(paths("profile"), vec!["/civil/name", "/civil/alignment", "/civil/pvis"]);',
    'assert!(paths("profile").is_empty());',
    'assert_eq!(paths("profile"), vec!["/civil/name", "/civil/alignment", "/civil/pvis"]);',
)
# 3. src/app/plugin/writes.rs — entity.create@1 support for alignment & profile
OLD_CREATE_ENUM = """    TinSurface { name: String },
}

impl CreateArgs {
    fn kind_id(&self) -> &'static str {
        match self {
            CreateArgs::CogoPoint { .. } => "cogo_point",
            CreateArgs::PointGroup { .. } => "point_group",
            CreateArgs::TinSurface { .. } => "tin_surface",
        }
    }

    /// What the item claims, for the rules between the items of one
    /// request: the surface name, the group name and the point number it
    /// would create (a number another item of the request takes would fail
    /// while applying, and the request is applied as a whole).
    fn claims(&self) -> (Option<&str>, Option<&str>, Option<u32>) {
        match self {
            CreateArgs::CogoPoint { number, .. } => (None, None, *number),
            CreateArgs::PointGroup { name, .. } => (None, Some(name), None),
            CreateArgs::TinSurface { name } => (Some(name), None, None),
        }
    }
}"""

NEW_CREATE_ENUM = """    TinSurface { name: String },
    Alignment {
        name: String,
        points: Vec<document::types::Vector2>,
        curves: Vec<document::classes::civil::VertexCurve>,
    },
    Profile {
        alignment: Handle,
        name: String,
        pvis: Vec<document::types::Vector2>,
        pcurves: Vec<document::classes::civil::VerticalCurve>,
    },
}

impl CreateArgs {
    fn kind_id(&self) -> &'static str {
        match self {
            CreateArgs::CogoPoint { .. } => "cogo_point",
            CreateArgs::PointGroup { .. } => "point_group",
            CreateArgs::TinSurface { .. } => "tin_surface",
            CreateArgs::Alignment { .. } => "alignment",
            CreateArgs::Profile { .. } => "profile",
        }
    }

    fn claims(&self) -> (Option<&str>, Option<&str>, Option<u32>) {
        match self {
            CreateArgs::CogoPoint { number, .. } => (None, None, *number),
            CreateArgs::PointGroup { name, .. } => (None, Some(name), None),
            CreateArgs::TinSurface { name } => (Some(name), None, None),
            CreateArgs::Alignment { .. } | CreateArgs::Profile { .. } => (None, None, None),
        }
    }
}"""

replace_once(WRITES, "CreateArgs::Alignment & Profile variants", "CreateArgs::Alignment {", OLD_CREATE_ENUM, NEW_CREATE_ENUM)

OLD_CREATE_APPLY = """            CreateArgs::TinSurface { name } => {
                let handle = document::classes::civil::add_tin_surface_with_properties(
                    document,
                    &document::classes::civil::SurfaceProperties {
                        name,
                        ..Default::default()
                    },
                    // No definition: the empty surface's shell, as the
                    // host's own create-without-source path serves it.
                    &[],
                    false,
                )
                .map_err(|e| e.to_string())?;
                changes.push((handle, crate::scene::ChangeKind::Added));
                Ok(handle)
            }
        }"""

NEW_CREATE_APPLY = """            CreateArgs::TinSurface { name } => {
                let handle = document::classes::civil::add_tin_surface_with_properties(
                    document,
                    &document::classes::civil::SurfaceProperties {
                        name,
                        ..Default::default()
                    },
                    &[],
                    false,
                )
                .map_err(|e| e.to_string())?;
                changes.push((handle, crate::scene::ChangeKind::Added));
                Ok(handle)
            }
            CreateArgs::Alignment { name, points, curves } => {
                let handle = document::classes::civil::add_alignment_of_kind(
                    document,
                    &name,
                    &points,
                    &curves,
                    document::classes::civil::AlignmentKind::Centerline,
                    None,
                )
                .map_err(|e| e.to_string())?;
                changes.push((handle, crate::scene::ChangeKind::Added));
                Ok(handle)
            }
            CreateArgs::Profile { alignment, name, pvis, pcurves } => {
                let handle = document::classes::civil::add_profile_with_curves(
                    document,
                    alignment,
                    &name,
                    &pvis,
                    &pcurves,
                    None,
                )
                .map_err(|e| e.to_string())?;
                changes.push((alignment, crate::scene::ChangeKind::Modified));
                changes.push((handle, crate::scene::ChangeKind::Added));
                Ok(handle)
            }
        }"""

replace_once(WRITES, "CreateArgs::apply Alignment & Profile", "add_alignment_of_kind(", OLD_CREATE_APPLY, NEW_CREATE_APPLY)

OLD_VALIDATE_DISPATCH = """    let args = match kind.id {
        "cogo_point" => cogo_point_args(&mut errors, &served, document),
        "point_group" => point_group_args(&mut errors, &served, document),
        "tin_surface" => tin_surface_args(&mut errors, &served, document),"""

NEW_VALIDATE_DISPATCH = """    let args = match kind.id {
        "cogo_point" => cogo_point_args(&mut errors, &served, document),
        "point_group" => point_group_args(&mut errors, &served, document),
        "tin_surface" => tin_surface_args(&mut errors, &served, document),
        "alignment" => alignment_args(&mut errors, &served, document),
        "profile" => profile_args(&mut errors, &served, document),"""

replace_once(WRITES, "validate_params alignment & profile arms", "alignment_args(&mut errors", OLD_VALIDATE_DISPATCH, NEW_VALIDATE_DISPATCH)

replace_once(
    WRITES,
    "alignment_args & profile_args helpers",
    "fn alignment_args(",
    "fn cogo_point_args(",
    WRITES_HELPERS.lstrip("\n") + "\nfn cogo_point_args(",
)
# 4. src/app/plugin/updates.rs — entity.delete@1 support for alignment & profile
replace_once(
    UPDATES,
    "Task::DeleteCivilEntity variant",
    "DeleteCivilEntity { handle: Handle",
    "    DeletePoint(DeletePoint),\n}",
    "    DeletePoint(DeletePoint),\n    DeleteCivilEntity { handle: Handle, kind_id: &'static str },\n}",
)
replace_once(
    UPDATES,
    "Task::handle DeleteCivilEntity",
    "Task::DeleteCivilEntity { handle, .. } => *handle,",
    "            Task::DeletePoint(task) => task.handle,",
    "            Task::DeletePoint(task) => task.handle,\n            Task::DeleteCivilEntity { handle, .. } => *handle,",
)
replace_once(
    UPDATES,
    "Task::claims DeleteCivilEntity",
    "Task::DeletePoint(_) | Task::DeleteCivilEntity { .. }",
    "            Task::DeletePoint(_) => (None, None, None),",
    "            Task::DeletePoint(_) | Task::DeleteCivilEntity { .. } => (None, None, None),",
)
replace_once(
    UPDATES,
    "Task::apply DeleteCivilEntity",
    "Task::DeleteCivilEntity { handle, kind_id } => {",
    """                Ok(Applied {
                    handle,
                    kind_id: "cogo_point",
                    number: Some(number),
                    groups,
                })
            }
        }""",
    """                Ok(Applied {
                    handle,
                    kind_id: "cogo_point",
                    number: Some(number),
                    groups,
                })
            }
            Task::DeleteCivilEntity { handle, kind_id } => {
                context.session.document_mut().remove_entity(handle);
                changes.push((handle, crate::scene::ChangeKind::Removed));
                Ok(Applied {
                    handle,
                    kind_id,
                    number: None,
                    groups: Vec::new(),
                })
            }
        }""",
)
replace_once(
    UPDATES,
    "Overlay::record DeleteCivilEntity",
    "Task::DeleteCivilEntity { .. } => {}",
    """                        GroupNow {
                            name: group.name.clone(),
                            description: group.description.clone(),
                            numbers: group.numbers.clone(),
                        },
                    ));
                }
            }
        }
    }""",
    """                        GroupNow {
                            name: group.name.clone(),
                            description: group.description.clone(),
                            numbers: group.numbers.clone(),
                        },
                    ));
                }
            }
            Task::DeleteCivilEntity { .. } => {}
        }
    }""",
)
replace_once(
    UPDATES,
    "judge_delete alignment & profile support",
    'if matches!(kind.id, "alignment" | "profile") {',
    """    expected_revision(map, revision)?;
    // The drawing's point support, as the change op reads it: the removal
    // and its cascade run the host's point and point-group setters, which
    // refuse (or rebuild and drop) a drawing whose support does not hold.
    if let Some((code, reason)) = point_support_refusal(document) {
        return Err(refused(code, &reason, Vec::new()));
    }""",
    """    expected_revision(map, revision)?;
    if matches!(kind.id, "alignment" | "profile") {
        return Ok(Task::DeleteCivilEntity { handle, kind_id: kind.id });
    }
    if let Some((code, reason)) = point_support_refusal(document) {
        return Err(refused(code, &reason, Vec::new()));
    }""",
)

w = max(len(r[0]) for r in report)
print(("CHECK ONLY — nothing written\n" if CHECK else "") + "\n".join(f"{s:<{w}}  {p}  [{l}]" for s, p, l in report))
bad = [r for r in report if r[0].startswith("**FAILED")]
print("\n%d edits, %d failed" % (len(report), len(bad)))
sys.exit(1 if bad else 0)
