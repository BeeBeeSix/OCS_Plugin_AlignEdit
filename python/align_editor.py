"""
Open CAD Studio — AECC_ALIGNMENT Plan & Profile MCP Editor (v28)

New in v28: Load reads the real alignment + profile through the new OCS civil_alignment op (polyline fallback).
New in v27: contoured Plan view (minor interval input, major = 5x).
New in v26 (on top of v25):
  1. Drag-and-drop grips: yellow PI circles (Plan) and green PVI triangles (Profile).
  2. Plan <-> Profile station tracker (cross-hair + perpendicular tick + "Sta X+XX.XX").
  3. Multi-TIN surface sampling along the alignment with a Surface Manager
     (visibility, min/max elevation, cut/fill vs. design grade, external surfaces).
"""
import argparse
import json
import math
import os
import socket
import subprocess
import sys
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from PySide6.QtCore import QPointF, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QColorDialog, QComboBox, QDoubleSpinBox, QFileDialog,
    QHBoxLayout, QHeaderView, QLabel, QMainWindow, QMessageBox, QPlainTextEdit,
    QPushButton, QSplitter, QTableWidget, QTableWidgetItem, QTabWidget,
    QVBoxLayout, QWidget
)
import pyqtgraph as pg

pg.setConfigOptions(antialias=True)


# OCS_EXE = r"U:\GITHUB\MyOpenCADStudio\target\release\OpenCADStudio.exe"

# Entity types probed in the live session when sampling surfaces
SURFACE_QUERY_TYPES = ("3DFace", "PolyfaceMesh", "PolygonMesh", "SubDMesh", "TinSurface", "Surface")

SURFACE_PALETTE = ["#ffa726", "#66bb6a", "#42a5f5", "#ab47bc", "#ef5350", "#26c6da", "#d4e157", "#8d6e63"]
GRIP_PICK_PX = 14          # pixel radius for grabbing a grip
PLAN_HOVER_PX = 40         # max pixel distance from alignment for plan hover/click tracking
YELLOW = "#ffd600"
GREEN = "#00e676"
ACTIVE = "#ff6d00"


@dataclass
class HorizontalPI:
    station: float
    easting: float
    northing: float
    radius: float = 0.0
    spiral_in: float = 0.0
    spiral_out: float = 0.0


@dataclass
class VerticalPVI:
    station: float
    elevation: float
    curve_length: float = 0.0
    grade_in: float = 0.0
    grade_out: float = 0.0


@dataclass(eq=False)
class SurfaceModel:
    name: str
    source: str                      # "CAD" | "External"
    tris: np.ndarray                 # (N, 3, 3) -> [tri][vertex][x,y,z]
    color: str = "#ffffff"
    visible: bool = True
    detail: str = ""
    sta: Optional[np.ndarray] = None
    elev: Optional[np.ndarray] = None
    stats: Dict[str, float] = field(default_factory=dict)
    _grid: Any = None

    def grid(self) -> "TinGrid":
        if self._grid is None:
            self._grid = TinGrid(self.tris)
        return self._grid


def unwrap_exception(exc: BaseException) -> str:
    cur = exc
    while hasattr(cur, "exceptions") and getattr(cur, "exceptions"):
        cur = cur.exceptions[0]
    return f"{type(cur).__name__}: {cur}"


def parse_mcp_json(result: Any) -> Any:
    if hasattr(result, "structuredContent") and result.structuredContent is not None:
        return result.structuredContent
    texts: List[str] = []
    for block in getattr(result, "content", []) or []:
        txt = getattr(block, "text", None)
        if txt is not None:
            texts.append(txt)
    joined = "\n".join(texts).strip()
    if not joined:
        return {}
    try:
        return json.loads(joined)
    except Exception:
        return {"raw_text": joined}


# ----------------------------------------------------------------------------------
# Plan / profile geometry helpers
# ----------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------
# Horizontal geometry: tangents + spiral-arc-spiral curves, stationed along the true path
# ----------------------------------------------------------------------------------
_PATH_CACHE: Dict[str, Any] = {"key": None, "path": None}


def _curve_local(signed_r: float, l1: float, l2: float, delta: float):
    """Spiral(l1) - arc - spiral(l2) in a local frame: starts at (0,0) heading +x, turns by `delta`.
    Returns (xs, ys, end_x, end_y) or None when the spirals are too long for the deflection."""
    k = 1.0 / signed_r
    la = abs(signed_r) * abs(delta) - (l1 + l2) / 2.0
    if la < -1e-9:
        return None
    la = max(la, 0.0)
    xs, ys = [0.0], [0.0]
    x = y = theta = 0.0
    for length, k0, k1 in ((l1, 0.0, k), (la, k, k), (l2, k, 0.0)):
        if length <= 1e-12:
            continue
        n = max(2, int(math.ceil(length / 0.25)))
        ds = length / n
        s_mid = (np.arange(n) + 0.5) * ds
        th = theta + k0 * s_mid + (k1 - k0) * s_mid ** 2 / (2.0 * length)
        cx = x + np.cumsum(np.cos(th) * ds)
        cy = y + np.cumsum(np.sin(th) * ds)
        xs.extend(cx.tolist())
        ys.extend(cy.tolist())
        x, y = float(cx[-1]), float(cy[-1])
        theta += (k0 + k1) * length / 2.0
    return np.array(xs), np.array(ys), x, y


def build_alignment_path(pis: List["HorizontalPI"]) -> Dict[str, Any]:
    """Dense path of the alignment with cumulative stations. A PI with radius > 0 gets a curve
    (with spiral_in / spiral_out transitions); an impossible curve falls back to a sharp corner."""
    n = len(pis)
    P = [(p.easting, p.northing) for p in pis]
    out: Dict[str, Any] = {"xs": np.array([P[0][0]] if n else [0.0]), "ys": np.array([P[0][1]] if n else [0.0]),
                           "sta": np.array([0.0]), "pi_sta": [0.0] * n, "length": 0.0, "warnings": [], "curves": []}
    if n < 2:
        return out
    seg_len, u = [], []
    for k in range(n - 1):
        dx, dy = P[k + 1][0] - P[k][0], P[k + 1][1] - P[k][1]
        L = math.hypot(dx, dy)
        seg_len.append(L)
        u.append((dx / L, dy / L) if L > 1e-12 else (1.0, 0.0))
    curves: List[Optional[Dict[str, Any]]] = [None] * n
    for i in range(1, n - 1):
        p = pis[i]
        if p.radius <= 0:
            continue
        cross = u[i - 1][0] * u[i][1] - u[i - 1][1] * u[i][0]
        dot = u[i - 1][0] * u[i][0] + u[i - 1][1] * u[i][1]
        delta = math.atan2(cross, dot)
        if abs(delta) < 1e-6 or abs(abs(delta) - math.pi) < 1e-3:
            continue
        loc = _curve_local((1 if delta > 0 else -1) * p.radius, max(p.spiral_in, 0.0), max(p.spiral_out, 0.0), delta)
        if loc is None:
            out["warnings"].append(f"PI-{i + 1}: spirals are too long for the deflection — drawn as a corner")
            continue
        cx, cy, ex, ey = loc
        t2 = ey / math.sin(delta)
        t1 = ex - t2 * math.cos(delta)
        curves[i] = {"t1": t1, "t2": t2, "cx": cx, "cy": cy}
    for k in range(n - 1):                      # the tangent between two curves must be long enough
        used = (curves[k]["t2"] if curves[k] else 0.0) + (curves[k + 1]["t1"] if k + 1 < n - 1 and curves[k + 1] else 0.0)
        if used > seg_len[k] + 1e-6:
            drop = k + 1 if (k + 1 < n - 1 and curves[k + 1]) else k
            out["warnings"].append(f"PI-{drop + 1}: curve does not fit between PIs — drawn as a corner")
            curves[drop] = None
    X, Y = [P[0][0]], [P[0][1]]
    pi_index: List[Tuple[int, float]] = [(0, 0.0)]
    for i in range(1, n):
        c = curves[i] if i < n - 1 else None
        if c:
            ux, uy = u[i - 1]
            tsx, tsy = P[i][0] - c["t1"] * ux, P[i][1] - c["t1"] * uy
            X.append(tsx)
            Y.append(tsy)
            pi_index.append((len(X) - 1, c["t1"]))
            th = math.atan2(uy, ux)
            ct, st = math.cos(th), math.sin(th)
            gx = tsx + c["cx"] * ct - c["cy"] * st
            gy = tsy + c["cx"] * st + c["cy"] * ct
            X.extend(gx[1:].tolist())
            Y.extend(gy[1:].tolist())
            out["curves"].append(i)
        else:
            X.append(P[i][0])
            Y.append(P[i][1])
            pi_index.append((len(X) - 1, 0.0))
    xs, ys = np.array(X), np.array(Y)
    sta = np.concatenate([[0.0], np.cumsum(np.hypot(np.diff(xs), np.diff(ys)))])
    out.update(xs=xs, ys=ys, sta=sta, length=float(sta[-1]),
               pi_sta=[float(sta[idx] + off) for idx, off in pi_index])
    return out


def get_path(pis: List["HorizontalPI"]) -> Dict[str, Any]:
    key = tuple((p.easting, p.northing, p.radius, p.spiral_in, p.spiral_out) for p in pis)
    if _PATH_CACHE["key"] != key:
        _PATH_CACHE["key"] = key
        _PATH_CACHE["path"] = build_alignment_path(pis)
    return _PATH_CACHE["path"]


def recalc_horizontal_stations(pis: List[HorizontalPI]) -> None:
    """PI stations measured along the real alignment (curves and spirals included)."""
    if not pis:
        return
    path = get_path(pis)
    for p, st in zip(pis, path["pi_sta"]):
        p.station = st
    pis[0].station = 0.0
    if len(pis) >= 2:
        pis[-1].station = path["length"]


def recalc_vertical_grades(pvis: List[VerticalPVI]) -> None:
    for i, pvi in enumerate(pvis):
        if i > 0:
            ds = pvi.station - pvis[i - 1].station
            pvi.grade_in = ((pvi.elevation - pvis[i - 1].elevation) / ds * 100.0) if abs(ds) > 1e-9 else 0.0
        else:
            pvi.grade_in = 0.0
        if i + 1 < len(pvis):
            ds = pvis[i + 1].station - pvi.station
            pvi.grade_out = ((pvis[i + 1].elevation - pvi.elevation) / ds * 100.0) if abs(ds) > 1e-9 else 0.0
        else:
            pvi.grade_out = 0.0


def _clamped_curve_length(pvis: List[VerticalPVI], i: int) -> float:
    """Curve length at interior PVI i, clamped exactly like v25's sampler."""
    L = max(0.0, pvis[i].curve_length)
    max_prev = (pvis[i].station - pvis[i - 1].station) * 2.0
    max_next = (pvis[i + 1].station - pvis[i].station) * 2.0
    return min(L, max(0.0, max_prev), max(0.0, max_next))


def sample_vertical_curve(pvis: List[VerticalPVI], samples_per_curve: int = 24) -> Tuple[List[float], List[float]]:
    if not pvis:
        return [], []
    if len(pvis) == 1:
        return [pvis[0].station], [pvis[0].elevation]

    recalc_vertical_grades(pvis)
    xs: List[float] = []
    ys: List[float] = []

    for i in range(len(pvis)):
        pvi = pvis[i]
        if i == 0 or i == len(pvis) - 1 or pvi.curve_length <= 1e-6:
            xs.append(pvi.station)
            ys.append(pvi.elevation)
            continue

        L = _clamped_curve_length(pvis, i)
        if L <= 1e-6:
            xs.append(pvi.station)
            ys.append(pvi.elevation)
            continue

        g1 = pvi.grade_in / 100.0
        g2 = pvi.grade_out / 100.0
        bvc_s = pvi.station - L / 2.0
        bvc_z = pvi.elevation - g1 * (L / 2.0)
        r = (g2 - g1) / L

        for k in range(samples_per_curve + 1):
            t = (L * k) / samples_per_curve
            xs.append(bvc_s + t)
            ys.append(bvc_z + g1 * t + 0.5 * r * (t ** 2))

    return xs, ys


def vertical_curve_defs(pvis: List[VerticalPVI]) -> List[Tuple[float, float, float, float, float]]:
    """[(bvc_sta, evc_sta, bvc_z, g1, r)] for every interior parabolic curve."""
    recalc_vertical_grades(pvis)
    defs = []
    for i in range(1, len(pvis) - 1):
        if pvis[i].curve_length <= 1e-6:
            continue
        L = _clamped_curve_length(pvis, i)
        if L <= 1e-6:
            continue
        g1 = pvis[i].grade_in / 100.0
        g2 = pvis[i].grade_out / 100.0
        defs.append((pvis[i].station - L / 2.0, pvis[i].station + L / 2.0,
                     pvis[i].elevation - g1 * L / 2.0, g1, (g2 - g1) / L))
    return defs


def design_elev_at(pvis: List[VerticalPVI], s: float, defs=None) -> float:
    """Exact design-grade (FG) elevation at station s; NaN outside the PVI range."""
    n = len(pvis)
    if n == 0:
        return float("nan")
    if n == 1:
        return pvis[0].elevation if abs(s - pvis[0].station) < 1e-9 else float("nan")
    if s < pvis[0].station - 1e-9 or s > pvis[-1].station + 1e-9:
        return float("nan")
    if defs is None:
        defs = vertical_curve_defs(pvis)
    for bvc_s, evc_s, bvc_z, g1, r in defs:
        if bvc_s <= s <= evc_s:
            t = s - bvc_s
            return bvc_z + g1 * t + 0.5 * r * t * t
    for i in range(n - 1):
        a, b = pvis[i], pvis[i + 1]
        if a.station <= s <= b.station:
            ds = b.station - a.station
            return a.elevation if ds < 1e-12 else a.elevation + (b.elevation - a.elevation) * (s - a.station) / ds
    return float("nan")


def plan_point_at(pis: List[HorizontalPI], s: float) -> Tuple[float, float, float, float]:
    """(E, N, tangent_dE, tangent_dN) at station s along the true alignment path."""
    if not pis:
        return 0.0, 0.0, 1.0, 0.0
    if len(pis) == 1:
        return pis[0].easting, pis[0].northing, 1.0, 0.0
    path = get_path(pis)
    xs, ys, sta = path["xs"], path["ys"], path["sta"]
    s = min(max(s, 0.0), float(sta[-1]))
    i1 = int(min(max(np.searchsorted(sta, s), 1), len(sta) - 1))
    i0 = i1 - 1
    seg = float(sta[i1] - sta[i0])
    t = (s - float(sta[i0])) / seg if seg > 1e-12 else 0.0
    dx, dy = float(xs[i1] - xs[i0]), float(ys[i1] - ys[i0])
    L = math.hypot(dx, dy) or 1.0
    return float(xs[i0] + dx * t), float(ys[i0] + dy * t), dx / L, dy / L


def nearest_station(pis: List[HorizontalPI], x: float, y: float) -> Tuple[float, float]:
    """(station, distance) of the closest point on the true alignment path to (x, y)."""
    if len(pis) < 2:
        return 0.0, (math.hypot(x - pis[0].easting, y - pis[0].northing) if pis else float("inf"))
    path = get_path(pis)
    xs, ys, sta = path["xs"], path["ys"], path["sta"]
    ax, ay, bx, by = xs[:-1], ys[:-1], xs[1:], ys[1:]
    dx, dy = bx - ax, by - ay
    l2 = dx * dx + dy * dy
    with np.errstate(divide="ignore", invalid="ignore"):
        t = np.where(l2 > 1e-18, ((x - ax) * dx + (y - ay) * dy) / l2, 0.0)
    t = np.clip(t, 0.0, 1.0)
    d = np.hypot(x - (ax + dx * t), y - (ay + dy * t))
    k = int(np.argmin(d))
    return float(sta[k] + t[k] * math.sqrt(float(l2[k]))), float(d[k])


def fmt_sta(s: float) -> str:
    """Chainage as X+XX.XX (100 m stations)."""
    if s is None or not math.isfinite(s):
        return "—"
    sign = "-" if s < 0 else ""
    s = abs(s)
    hundreds = int(s // 100.0)
    rem = s - hundreds * 100.0
    if round(rem, 2) >= 100.0:
        hundreds += 1
        rem = 0.0
    return f"{sign}{hundreds}+{rem:05.2f}"


def azimuth_deg(a: HorizontalPI, b: HorizontalPI) -> float:
    return math.degrees(math.atan2(b.easting - a.easting, b.northing - a.northing)) % 360.0


def build_landxml_12(name: str, pis: List[HorizontalPI], pvis: List[VerticalPVI]) -> str:
    recalc_horizontal_stations(pis)
    recalc_vertical_grades(pvis)
    total_len = pis[-1].station if pis else 0.0

    root = ET.Element("LandXML", {
        "xmlns": "http://www.landxml.org/schema/LandXML-1.2",
        "xmlns:xsi": "http://www.w3.org/2001/XMLSchema-instance",
        "version": "1.2",
        "date": "2026-12-04",
        "time": "11:00:00",
    })
    units = ET.SubElement(root, "Units")
    ET.SubElement(units, "Metric", {
        "areaUnit": "squareMeter",
        "linearUnit": "meter",
        "volumeUnit": "cubicMeter",
        "temperatureUnit": "celsius",
        "pressureUnit": "milliBars",
        "angularUnit": "decimal degrees",
        "directionUnit": "decimal degrees",
    })
    aligns = ET.SubElement(root, "Alignments", {"name": "AlignEdit_Export"})
    align = ET.SubElement(aligns, "Alignment", {
        "name": name,
        "length": f"{total_len:.6f}",
        "staStart": f"{pis[0].station if pis else 0.0:.6f}",
    })

    coord_geom = ET.SubElement(align, "CoordGeom")
    for i in range(len(pis) - 1):
        p1, p2 = pis[i], pis[i + 1]
        seg_len = math.hypot(p2.easting - p1.easting, p2.northing - p1.northing)
        line = ET.SubElement(coord_geom, "Line", {
            "length": f"{seg_len:.6f}",
            "staStart": f"{p1.station:.6f}",
        })
        ET.SubElement(line, "Start").text = f"{p1.northing:.6f} {p1.easting:.6f}"
        ET.SubElement(line, "End").text = f"{p2.northing:.6f} {p2.easting:.6f}"

    if pvis:
        profile = ET.SubElement(align, "Profile", {"name": f"{name}_FG"})
        prof_align = ET.SubElement(profile, "ProfAlign", {"name": f"{name}_Design"})
        for i, pvi in enumerate(pvis):
            if 0 < i < len(pvis) - 1 and pvi.curve_length > 1e-6:
                para = ET.SubElement(prof_align, "ParaCurve", {
                    "length": f"{pvi.curve_length:.6f}",
                })
                para.text = f"{pvi.station:.6f} {pvi.elevation:.6f}"
            else:
                node = ET.SubElement(prof_align, "PVI")
                node.text = f"{pvi.station:.6f} {pvi.elevation:.6f}"

    ET.indent(root, space="  ")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode")


# ----------------------------------------------------------------------------------
# TIN surface support
# ----------------------------------------------------------------------------------
def find_point_lists(obj: Any, path: str = "") -> List[Tuple[str, List[List[float]]]]:
    """Find every list of >=2 numeric [x, y(, z)] points in a JSON blob -> [(dotted.path, [[x,y],...])]."""
    out: List[Tuple[str, List[List[float]]]] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            out += find_point_lists(v, f"{path}.{k}" if path else str(k))
    elif isinstance(obj, list):
        pts: List[List[float]] = []
        for p in obj:
            if isinstance(p, (list, tuple)) and len(p) >= 2 and all(isinstance(c, (int, float)) for c in p[:2]):
                pts.append([float(p[0]), float(p[1])])
            elif isinstance(p, dict) and "x" in p and "y" in p:
                pts.append([float(p["x"]), float(p["y"])])
            else:
                pts = []
                break
        if len(pts) >= 2:
            out.append((path, pts))
        else:
            for n, v in enumerate(obj[:50]):
                if isinstance(v, (dict, list)):
                    out += find_point_lists(v, f"{path}[{n}]")
    return out


def is_surface_class(tag_txt: str) -> bool:
    t = tag_txt.upper()
    return "SURFACE" in t or "_TIN" in t or "TIN_" in t or "TINSURF" in t


class TinGrid:
    """Uniform-grid spatial index for fast point-in-triangle elevation queries."""

    def __init__(self, tris: np.ndarray):
        self.tris = tris
        xy = tris[:, :, :2]
        mn = xy.min(axis=1)
        mx = xy.max(axis=1)
        self.x0 = float(mn[:, 0].min())
        self.y0 = float(mn[:, 1].min())
        ext = max(float(mx[:, 0].max()) - self.x0, float(mx[:, 1].max()) - self.y0, 1e-6)
        size = np.maximum(mx - mn, 1e-9).max(axis=1)
        self.cell = max(float(np.median(size)) * 1.5, ext / 1500.0, 1e-6)
        ix0 = np.floor((mn[:, 0] - self.x0) / self.cell).astype(int)
        iy0 = np.floor((mn[:, 1] - self.y0) / self.cell).astype(int)
        ix1 = np.floor((mx[:, 0] - self.x0) / self.cell).astype(int)
        iy1 = np.floor((mx[:, 1] - self.y0) / self.cell).astype(int)
        cells: Dict[Tuple[int, int], Any] = {}
        for k in range(len(tris)):
            for ix in range(ix0[k], ix1[k] + 1):
                for iy in range(iy0[k], iy1[k] + 1):
                    cells.setdefault((ix, iy), []).append(k)
        self.cells = cells

    def z_at(self, x: float, y: float) -> float:
        key = (int(math.floor((x - self.x0) / self.cell)), int(math.floor((y - self.y0) / self.cell)))
        c = self.cells.get(key)
        if c is None:
            return float("nan")
        if isinstance(c, list):
            c = np.asarray(c, dtype=np.int64)
            self.cells[key] = c
        tr = self.tris[c]
        x1, y1, z1 = tr[:, 0, 0], tr[:, 0, 1], tr[:, 0, 2]
        x2, y2, z2 = tr[:, 1, 0], tr[:, 1, 1], tr[:, 1, 2]
        x3, y3, z3 = tr[:, 2, 0], tr[:, 2, 1], tr[:, 2, 2]
        den = (y2 - y3) * (x1 - x3) + (x3 - x2) * (y1 - y3)
        with np.errstate(divide="ignore", invalid="ignore"):
            l1 = ((y2 - y3) * (x - x3) + (x3 - x2) * (y - y3)) / den
            l2 = ((y3 - y1) * (x - x3) + (x1 - x3) * (y - y3)) / den
        l3 = 1.0 - l1 - l2
        eps = 1e-9
        inside = (np.abs(den) > 1e-14) & (l1 >= -eps) & (l2 >= -eps) & (l3 >= -eps)
        if not inside.any():
            return float("nan")
        k = int(np.argmax(inside))
        return float(l1[k] * z1[k] + l2[k] * z2[k] + l3[k] * z3[k])


def _clean_tris(tris: List[Any]) -> np.ndarray:
    arr = np.asarray(tris, dtype=float).reshape(-1, 3, 3)
    ok = np.isfinite(arr).all(axis=(1, 2))
    return arr[ok]


def _as_point(p: Any) -> Optional[Tuple[float, float, float]]:
    try:
        if isinstance(p, dict):
            x = p.get("x", p.get("X", p.get("easting", p.get("e"))))
            y = p.get("y", p.get("Y", p.get("northing", p.get("n"))))
            z = p.get("z", p.get("Z", p.get("elevation", p.get("elev"))))
            if x is None or y is None:
                return None
            return float(x), float(y), float("nan") if z is None else float(z)
        if isinstance(p, (list, tuple)) and len(p) >= 2 and all(isinstance(v, (int, float)) for v in p[:3]):
            return float(p[0]), float(p[1]), float(p[2]) if len(p) >= 3 else float("nan")
    except Exception:
        return None
    return None


def _is_int_like(v: Any) -> bool:
    return isinstance(v, (int, float)) and float(v).is_integer()


def _as_face_list(v: List[Any]) -> Optional[List[List[int]]]:
    if v and all(isinstance(f, (list, tuple)) and 3 <= len(f) <= 4 and all(_is_int_like(i) for i in f) for f in v):
        return [[int(i) for i in f] for f in v]
    if v and all(_is_int_like(i) for i in v) and len(v) % 3 == 0:
        return [[int(v[i]), int(v[i + 1]), int(v[i + 2])] for i in range(0, len(v), 3)]
    return None


def _find_mesh(obj: Any, depth: int = 0):
    """Heuristically hunt a JSON blob for (points, faces, direct_triangles)."""
    pts = faces = direct = None
    if depth > 8:
        return pts, faces, direct
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            if not isinstance(v, list) or not v:
                continue
            if direct is None and "tri" in kl and all(
                isinstance(t, (list, tuple)) and len(t) == 3 and all(_as_point(p) for p in t) for t in v
            ):
                direct = [[_as_point(p) for p in t] for t in v]
                continue
            if pts is None and any(w in kl for w in ("vert", "point", "node", "pnt", "corner")):
                cand = [_as_point(p) for p in v]
                if all(c is not None for c in cand):
                    pts = cand
                    continue
                if all(isinstance(n, (int, float)) for n in v) and len(v) % 3 == 0 and len(v) >= 9:
                    pts = [tuple(float(a) for a in v[i:i + 3]) for i in range(0, len(v), 3)]
                    continue
            if faces is None and any(w in kl for w in ("face", "tri", "index", "indices")):
                f = _as_face_list(v)
                if f:
                    faces = f
                    continue
        if pts is None and direct is None:
            for v in obj.values():
                if isinstance(v, (dict, list)):
                    p2, f2, d2 = _find_mesh(v, depth + 1)
                    if p2 is not None or d2 is not None:
                        return p2, f2 if faces is None else faces, d2
    elif isinstance(obj, list):
        for v in obj[:50]:
            if isinstance(v, (dict, list)):
                p2, f2, d2 = _find_mesh(v, depth + 1)
                if p2 is not None or d2 is not None:
                    return p2, f2, d2
    return pts, faces, direct


def _faces_to_tris(pts: List[Tuple[float, float, float]], faces: List[List[int]]) -> List[Any]:
    if not faces or not pts:
        return []
    nz = [abs(i) for f in faces for i in f if i != 0]
    if not nz:
        return []
    has_neg = any(i < 0 for f in faces for i in f)
    zero_in_tri = any(0 in f for f in faces if len(f) == 3)       # a 0 inside a plain triangle => 0-based
    one_based = has_neg or (not zero_in_tri and min(nz) >= 1 and max(nz) == len(pts))
    tris = []
    for f in faces:
        if one_based:
            ids = [abs(i) - 1 for i in f if i != 0]               # 0 is padding in DXF polyface records
        else:
            ids = [abs(i) for i in f]
        ids = [i for i in ids if 0 <= i < len(pts)]
        for k in range(1, len(ids) - 1):                          # fan triangulation (handles quads)
            tris.append([pts[ids[0]], pts[ids[k]], pts[ids[k + 1]]])
    return tris


def entity_to_tris(ent: Dict[str, Any]) -> Optional[np.ndarray]:
    pts, faces, direct = _find_mesh(ent)
    tris: List[Any] = []
    if direct:
        tris = direct
    elif pts is not None and faces:
        tris = _faces_to_tris(pts, faces)
    elif pts is not None and 3 <= len(pts) <= 4:      # single 3DFace
        tris = [[pts[0], pts[1], pts[2]]]
        if len(pts) == 4 and pts[3] != pts[2]:
            tris.append([pts[0], pts[2], pts[3]])
    if not tris:
        return None
    arr = _clean_tris(tris)
    return arr if len(arr) else None


def cad_surfaces_from_data(data: Dict[str, Any]) -> Tuple[List[SurfaceModel], List[str]]:
    surfs: List[SurfaceModel] = []
    notes: List[str] = []
    faces3d: Dict[str, List[np.ndarray]] = {}
    for stype in SURFACE_QUERY_TYPES:
        blk = data.get(f"type_{stype}")
        if blk is None:
            if f"type_{stype}_err" in data:
                notes.append(f"{stype}: {data[f'type_{stype}_err']}")
            continue
        ents = blk.get("entities", []) if isinstance(blk, dict) else (blk if isinstance(blk, list) else [])
        for ent in ents:
            if not isinstance(ent, dict):
                continue
            h = ent.get("handle", "?")
            layer = ent.get("layer") or (ent.get("properties") or {}).get("layer") or "0"
            tris = entity_to_tris(ent)
            if tris is None:
                notes.append(f"{stype} {h}: no triangles / Z values found in returned geometry (see log).")
                continue
            if stype == "3DFace":
                faces3d.setdefault(str(layer), []).append(tris)
            else:
                nm = ent.get("name") or f"{stype} {h}"
                surfs.append(SurfaceModel(nm, "CAD", tris, detail=f"{stype} handle {h}"))
    for layer, lst in faces3d.items():
        tris = np.concatenate(lst, axis=0)
        surfs.append(SurfaceModel(f"3DFace [{layer}]", "CAD", tris, detail=f"{len(lst)} 3DFace entities on layer {layer}"))
    for rec in data.get("arch_surfaces", []) or []:
        arch = rec.get("arch", {})
        h = rec.get("handle", "?")
        mesh = rec.get("mesh")
        if isinstance(mesh, dict) and mesh.get("ok") and mesh.get("pts") and mesh.get("tris"):
            P = np.asarray(mesh["pts"], dtype=float)
            T = np.asarray(mesh["tris"], dtype=int)
            tris = _clean_tris(P[T])
            nm = arch.get("name") or f"{arch.get('dxf_name', 'AECC_TIN_SURFACE')} {h}"
            surfs.append(SurfaceModel(str(nm), "CAD", tris,
                                      detail=f"{arch.get('dxf_name', '')} handle {h} — native mesh, {len(tris)} triangles"))
            continue
        if rec.get("mesh_err") or isinstance(mesh, dict):
            notes.append(f"{h}: civil_surface_mesh unavailable/refused: {rec.get('mesh_err') or mesh.get('error')}")
        tris = entity_to_tris(rec.get("full") or {})
        nm = arch.get("name") or f"{arch.get('dxf_name', 'Surface')} {h}"
        if tris is None:
            notes.append(f"{nm}: surface record found but no triangle/point data could be parsed (see log).")
            continue
        surfs.append(SurfaceModel(str(nm), "CAD", tris, detail=f"{arch.get('dxf_name', '')} handle {h}"))
    return surfs, notes


def _ln(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_landxml_surfaces(path: str) -> List[SurfaceModel]:
    root = ET.parse(path).getroot()
    out: List[SurfaceModel] = []
    for surf in root.iter():
        if _ln(surf.tag) != "Surface":
            continue
        name = surf.get("name", "Surface")
        pts: Dict[str, Tuple[float, float, float]] = {}
        faces: List[List[str]] = []
        for df in surf:
            if _ln(df.tag) != "Definition":
                continue
            seq = 0
            for el in df.iter():
                t = _ln(el.tag)
                if t == "P" and el.text:
                    seq += 1
                    vals = el.text.split()
                    if len(vals) >= 3:
                        n_, e_, z_ = float(vals[0]), float(vals[1]), float(vals[2])   # LandXML: N E Z
                        pts[el.get("id", str(seq))] = (e_, n_, z_)
                elif t == "F" and el.text:
                    if (el.get("i") or "").lower() in ("1", "true"):
                        continue
                    ids = el.text.split()[:3]
                    if len(ids) == 3:
                        faces.append(ids)
        tris = [[pts[a], pts[b], pts[c]] for a, b, c in faces if a in pts and b in pts and c in pts]
        if tris:
            out.append(SurfaceModel(f"{name}", "External", _clean_tris(tris),
                                    detail=f"{os.path.basename(path)} (LandXML)"))
    if not out:
        raise RuntimeError("No <Surface><Definition> with Pnts/Faces found in this LandXML file.")
    return out


def parse_dxf_surfaces(path: str) -> List[SurfaceModel]:
    with open(path, "r", errors="ignore") as f:
        lines = [ln.rstrip("\r\n") for ln in f]
    recs: List[Tuple[str, List[Tuple[int, str]]]] = []
    cur: Optional[Tuple[str, List[Tuple[int, str]]]] = None
    for i in range(0, len(lines) - 1, 2):
        try:
            code = int(lines[i].strip())
        except ValueError:
            continue
        val = lines[i + 1].strip()
        if code == 0:
            if cur:
                recs.append(cur)
            cur = (val, [])
        elif cur:
            cur[1].append((code, val))
    if cur:
        recs.append(cur)
    if not recs:
        raise RuntimeError("Not an ASCII DXF file (binary DXF is not supported).")

    section = None
    faces_by_layer: Dict[str, List[Any]] = {}
    meshes: List[Tuple[str, List[Any]]] = []
    poly: Optional[Dict[str, Any]] = None

    def g(pairs, code, default=0.0):
        for c, v in pairs:
            if c == code:
                try:
                    return float(v)
                except ValueError:
                    return default
        return default

    def layer_of(pairs):
        for c, v in pairs:
            if c == 8:
                return v
        return "0"

    for rtype, pairs in recs:
        if rtype == "SECTION":
            section = next((v for c, v in pairs if c == 2), None)
            continue
        if rtype == "ENDSEC":
            section = None
            continue
        if section != "ENTITIES":
            continue
        if rtype == "3DFACE":
            p = [(g(pairs, 10 + k), g(pairs, 20 + k), g(pairs, 30 + k)) for k in range(4)]
            tris = [[p[0], p[1], p[2]]]
            if p[3] != p[2]:
                tris.append([p[0], p[2], p[3]])
            faces_by_layer.setdefault(layer_of(pairs), []).extend(tris)
        elif rtype == "POLYLINE":
            flags = int(g(pairs, 70, 0))
            poly = {"pts": [], "faces": [], "layer": layer_of(pairs)} if flags & 64 else None
        elif rtype == "VERTEX" and poly is not None:
            flags = int(g(pairs, 70, 0))
            if flags & 64:
                poly["pts"].append((g(pairs, 10), g(pairs, 20), g(pairs, 30)))
            elif flags & 128:
                poly["faces"].append([int(g(pairs, c)) for c in (71, 72, 73, 74) if int(g(pairs, c, 0)) != 0])
        elif rtype == "SEQEND" and poly is not None:
            tris = _faces_to_tris(poly["pts"], poly["faces"])
            if tris:
                meshes.append((f"PolyfaceMesh [{poly['layer']}]", tris))
            poly = None

    out: List[SurfaceModel] = []
    base = os.path.basename(path)
    for layer, tris in faces_by_layer.items():
        out.append(SurfaceModel(f"{base} 3DFace [{layer}]", "External", _clean_tris(tris), detail=f"{len(tris)} faces (DXF)"))
    for nm, tris in meshes:
        out.append(SurfaceModel(f"{base} {nm}", "External", _clean_tris(tris), detail="DXF polyface"))
    if not out:
        raise RuntimeError("No 3DFACE or polyface-mesh entities found in this DXF.")
    return out


def parse_xyz_surface(path: str) -> List[SurfaceModel]:
    rows = []
    with open(path, "r", errors="ignore") as f:
        for line in f:
            parts = line.replace(",", " ").replace(";", " ").split()
            try:
                rows.append([float(parts[0]), float(parts[1]), float(parts[2])])
            except (ValueError, IndexError):
                continue
    if len(rows) < 3:
        raise RuntimeError("Unrecognised surface file (expected LandXML, ASCII DXF, or X,Y,Z point text).")
    pts = np.asarray(rows)
    try:
        from scipy.spatial import Delaunay
    except ImportError:
        raise RuntimeError("Point files need scipy to triangulate:  pip install scipy")
    tri = Delaunay(pts[:, :2])
    return [SurfaceModel(os.path.basename(path), "External", pts[tri.simplices], detail=f"{len(pts)} points (Delaunay)")]


def load_surface_file(path: str) -> List[SurfaceModel]:
    with open(path, "rb") as f:
        head = f.read(2048).decode("utf-8", errors="ignore")
    if head.lstrip().startswith("<"):
        return parse_landxml_surfaces(path)
    if "SECTION" in head:
        return parse_dxf_surfaces(path)
    return parse_xyz_surface(path)


def contour_levels(zmin: float, zmax: float, minor: float) -> List[float]:
    if not (math.isfinite(zmin) and math.isfinite(zmax)) or minor <= 0:
        return []
    k0 = int(math.ceil(zmin / minor - 1e-9))
    k1 = int(math.floor(zmax / minor + 1e-9))
    return [round(k * minor, 9) for k in range(k0, k1 + 1)]


def contour_segments(tris: np.ndarray, level: float) -> np.ndarray:
    """Marching-triangles: (M, 2, 2) array of [[x0,y0],[x1,y1]] segments where the TIN crosses `level`."""
    z = tris[:, :, 2]
    zmin, zmax = z.min(axis=1), z.max(axis=1)
    sel = (zmin <= level) & (zmax > level)
    if not sel.any():
        return np.empty((0, 2, 2))
    t = tris[sel]
    s = t[:, :, 2] - level
    s = np.where(s == 0.0, 1e-9, s)           # avoid degenerate on-vertex crossings
    pos = s > 0
    pts, masks = [], []
    for a, b in ((0, 1), (1, 2), (2, 0)):
        cross = pos[:, a] != pos[:, b]
        with np.errstate(divide="ignore", invalid="ignore"):
            f = s[:, a] / (s[:, a] - s[:, b])
        p = t[:, a, :2] + (t[:, b, :2] - t[:, a, :2]) * f[:, None]
        pts.append(p)
        masks.append(cross)
    P = np.stack(pts, axis=1)                   # (M,3,2)
    C = np.stack(masks, axis=1)                 # (M,3)
    ok = C.sum(axis=1) == 2
    return P[ok][C[ok]].reshape(-1, 2, 2)


def compute_surface_stats(sta: np.ndarray, eg: np.ndarray, fg: np.ndarray) -> Dict[str, float]:
    nan = float("nan")
    st = {"zmin": nan, "zmax": nan, "max_cut": nan, "max_fill": nan, "cut_area": nan, "fill_area": nan, "coverage": 0.0}
    valid = np.isfinite(eg)
    st["coverage"] = float(valid.mean() * 100.0) if len(eg) else 0.0
    if not valid.any():
        return st
    st["zmin"] = float(eg[valid].min())
    st["zmax"] = float(eg[valid].max())
    d = eg - fg                      # + : ground above design = CUT, - : FILL
    m = np.isfinite(d)
    if m.any():
        st["max_cut"] = float(max(d[m].max(), 0.0))
        st["max_fill"] = float(max(-d[m].min(), 0.0))
        ds = np.diff(sta)
        seg = m[:-1] & m[1:]
        cut = np.clip(np.where(m, d, 0.0), 0.0, None)
        fill = np.clip(np.where(m, -d, 0.0), 0.0, None)
        st["cut_area"] = float((((cut[:-1] + cut[1:]) / 2.0) * ds)[seg].sum())
        st["fill_area"] = float((((fill[:-1] + fill[1:]) / 2.0) * ds)[seg].sum())
    return st


import socket

class PluginIPCWorker(QThread):
    result_ready = Signal(str, object)
    error_occurred = Signal(str, str)
    progress_msg = Signal(str)

    def __init__(self, port: int, tag: str, payload: Dict[str, Any]):
        super().__init__()
        self.port = port
        self.tag = tag
        self.payload = payload

    def run(self):
        try:
            if self.port <= 0:
                self.error_occurred.emit(self.tag, "No --ipc-port provided (launch via OCS ALIGNEDIT command).")
                return
            self.progress_msg.emit(f"[{self.tag}] Sending request to OCS plugin (port {self.port})...")
            req = json.dumps({"tag": self.tag, "payload": self.payload}) + "\n"
            with socket.create_connection(("127.0.0.1", self.port), timeout=15.0) as sock:
                sock.sendall(req.encode("utf-8"))
                chunks: List[bytes] = []
                while True:
                    data = sock.recv(65536)
                    if not data:
                        break
                    chunks.append(data)
                    if b"\n" in data:
                        break
            raw = b"".join(chunks).decode("utf-8").strip()
            resp = json.loads(raw)
            if not resp.get("ok"):
                self.error_occurred.emit(self.tag, resp.get("error") or "Unknown plugin error")
                return
            self.result_ready.emit(self.tag, resp.get("data") or {})
        except Exception as exc:
            self.error_occurred.emit(self.tag, unwrap_exception(exc))



class GripViewBox(pg.ViewBox):
    """ViewBox that lets the owner grab draggable grips before the normal pan gesture."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.hit_test = None          # (scene_pos) -> Optional[int]
        self.on_drag_start = None     # (idx, view_pt_at_press)
        self.on_drag = None           # (idx, view_pt)
        self.on_drag_end = None       # (idx, view_pt)
        self._grip: Optional[int] = None

    def is_dragging(self) -> bool:
        return self._grip is not None

    def mouseDragEvent(self, ev, axis=None):
        if ev.button() == Qt.LeftButton and self.hit_test is not None:
            if ev.isStart():
                idx = self.hit_test(ev.buttonDownScenePos())
                if idx is not None:
                    self._grip = idx
                    ev.accept()
                    if self.on_drag_start:
                        self.on_drag_start(idx, self.mapSceneToView(ev.buttonDownScenePos()))
                    return
            elif self._grip is not None:
                ev.accept()
                pt = self.mapSceneToView(ev.scenePos())
                idx = self._grip
                if ev.isFinish():
                    self._grip = None
                    if self.on_drag_end:
                        self.on_drag_end(idx, pt)
                elif self.on_drag:
                    self.on_drag(idx, pt)
                return
        super().mouseDragEvent(ev, axis)


class AlignmentEditorWindow(QMainWindow):
    def __init__(self, ipc_port: int = 0):
        super().__init__()
        self.ipc_port = ipc_port
        self.setWindowTitle("Open CAD Studio — AECC_ALIGNMENT Plan & Profile Plugin Editor")
        self.resize(1480, 900)

        self.sessions: List[Dict[str, Any]] = []
        self.active_worker: Optional[PluginIPCWorker] = None

        self.alignment_handle: Optional[str] = None
        self.alignment_name: Optional[str] = None
        self.profile_handle: Optional[str] = None
        self.polyline_handle: Optional[str] = None

        self.horizontal_pis: List[HorizontalPI] = [
            HorizontalPI(0.0, 400068.536, 7000040.575, 0.0),
            HorizontalPI(136.655, 400124.432, 6999915.874, 0.0),
        ]
        self.vertical_pvis: List[VerticalPVI] = [
            VerticalPVI(0.0, 10.000, 0.0),
            VerticalPVI(68.000, 11.500, 30.0),
            VerticalPVI(136.655, 10.200, 0.0),
        ]
        recalc_horizontal_stations(self.horizontal_pis)
        recalc_vertical_grades(self.vertical_pvis)

        # interaction state
        self.drag_pi: Optional[int] = None
        self.drag_pvi: Optional[int] = None
        self._drag_off = (0.0, 0.0)
        self._drag_label: Optional[pg.TextItem] = None
        self.track_sta: Optional[float] = None
        self.track_pinned = False
        self._hover_cursor: Dict[str, bool] = {"plan": False, "prof": False}
        self._plan_labels: List[pg.TextItem] = []
        self._prof_labels: List[pg.TextItem] = []

        # surfaces
        self.surfaces: List[SurfaceModel] = []
        self._surface_curves: List[pg.PlotDataItem] = []
        self._palette_idx = 0
        self._contour_items: List[pg.PlotDataItem] = []
        self._contour_labels: List[pg.TextItem] = []
        self._contour_timer = QTimer(self)
        self._contour_timer.setSingleShot(True)
        self._contour_timer.setInterval(250)
        self._contour_timer.timeout.connect(self._rebuild_contours)
        self._resample_timer = QTimer(self)
        self._resample_timer.setSingleShot(True)
        self._resample_timer.setInterval(200)
        self._resample_timer.timeout.connect(self._sample_all_surfaces)

        self._init_ui()
        self._init_plot_items()
        self._populate_tables()
        self._refresh_plots()
        self._fit_views()
        if self.ipc_port > 0:
            self.session_combo.hide()
            self.refresh_btn.hide()
            self.kill_mcp_btn.hide()
            self.load_from_cad()
        else:
            self.status_label.setText("Standalone mode (no --ipc-port). Launch from Open CAD Studio with ALIGNEDIT.")


    # ------------------------------------------------------------------ UI
    def _init_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)

        top_bar = QHBoxLayout()
        top_bar.addWidget(QLabel("Active Session:"))
        self.session_combo = QComboBox()
        self.session_combo.setMinimumWidth(300)
        top_bar.addWidget(self.session_combo)

        self.refresh_btn = QPushButton("Refresh Sessions")
        self.refresh_btn.clicked.connect(self.refresh_sessions)
        top_bar.addWidget(self.refresh_btn)

        self.kill_mcp_btn = QPushButton("Kill Stale MCP Workers")
        self.kill_mcp_btn.clicked.connect(self.kill_stale_mcp_workers)
        top_bar.addWidget(self.kill_mcp_btn)

        self.load_btn = QPushButton("Load AECC_ALIGNMENT")
        self.load_btn.clicked.connect(self.load_from_cad)
        top_bar.addWidget(self.load_btn)

        self.add_row_btn = QPushButton("+ Add PI / PVI")
        self.add_row_btn.clicked.connect(self.add_row)
        top_bar.addWidget(self.add_row_btn)

        self.del_row_btn = QPushButton("- Delete Row")
        self.del_row_btn.clicked.connect(self.delete_row)
        top_bar.addWidget(self.del_row_btn)

        self.export_xml_btn = QPushButton("Export LandXML 1.2...")
        self.export_xml_btn.clicked.connect(self.export_landxml_dialog)
        top_bar.addWidget(self.export_xml_btn)

        self.discover_btn = QPushButton("Discover OCS API")
        self.discover_btn.setToolTip("Logs the core OCS read/command/op hints needed to wire geometry edits (use Save Diagnostic afterwards).")
        self.discover_btn.clicked.connect(self.discover_api)
        top_bar.addWidget(self.discover_btn)

        self.push_btn = QPushButton("Push to OCS (create alignment + profile)")
        self.push_btn.clicked.connect(self.push_to_cad)
        top_bar.addWidget(self.push_btn)
        top_bar.addStretch()
        main_layout.addLayout(top_bar)

        opt_bar = QHBoxLayout()
        self.zoom_btn = QPushButton("Zoom Extents")
        self.zoom_btn.clicked.connect(self._fit_views)
        opt_bar.addWidget(self.zoom_btn)
        self.lock_ends_chk = QCheckBox("Tie profile ends to alignment (Sta 0 → length)")
        self.lock_ends_chk.setChecked(True)
        self.lock_ends_chk.setToolTip(
            "On: first PVI stays at Sta 0 and the last PVI follows the alignment end when PIs move.\n"
            "Off: PVI stations are fully free."
        )
        self.lock_ends_chk.toggled.connect(lambda _: self._after_model_edit(fit=False))
        opt_bar.addWidget(self.lock_ends_chk)
        opt_bar.addWidget(QLabel("   "))
        self.contour_chk = QCheckBox("Plan contours")
        self.contour_chk.setChecked(True)
        self.contour_chk.setToolTip("Draw contours of the visible TIN surfaces in the Plan view.")
        self.contour_chk.toggled.connect(lambda _: self._rebuild_contours())
        opt_bar.addWidget(self.contour_chk)
        opt_bar.addWidget(QLabel("Minor interval (m):"))
        self.minor_spin = QDoubleSpinBox()
        self.minor_spin.setRange(0.01, 1000.0)
        self.minor_spin.setDecimals(3)
        self.minor_spin.setSingleStep(0.25)
        self.minor_spin.setValue(0.5)
        self.minor_spin.valueChanged.connect(lambda _: (self._update_major_label(), self._contour_timer.start()))
        opt_bar.addWidget(self.minor_spin)
        self.major_lbl = QLabel()
        opt_bar.addWidget(self.major_lbl)
        self._update_major_label()
        self.push_contours_btn = QPushButton("Push Contours to CAD")
        self.push_contours_btn.setToolTip("Write visible minor and major surface contours to OpenCADStudio as elevated 2D LwPolylines.")
        self.push_contours_btn.clicked.connect(self.push_contours_to_cad)
        opt_bar.addWidget(self.push_contours_btn)

        opt_bar.addWidget(QLabel("  Drag yellow PI / green PVI grips · hover or click either view to track station · Esc/double-click releases pin"))
        opt_bar.addStretch()
        main_layout.addLayout(opt_bar)

        self.status_label = QLabel("Ready.")
        main_layout.addWidget(self.status_label)
        self.track_label = QLabel("Station tracker: move the cursor over the Plan or Profile view.")
        self.track_label.setStyleSheet("font-family: Consolas, monospace; color: #ffd600;")
        main_layout.addWidget(self.track_label)

        center_splitter = QSplitter(Qt.Horizontal)

        self.tabs = QTabWidget()
        self.plan_table = self._build_table(
            ["Station", "Easting (X)", "Northing (Y)", "Radius", "Spiral In", "Spiral Out",
             "Tangent Len", "Deflection (°)"]
        )
        self.profile_table = self._build_table(
            ["Station", "Elevation (Z)", "Curve Length", "Grade In (%)", "Grade Out (%)"]
        )
        self.tabs.addTab(self.plan_table, "Plan (Horizontal PIs)")
        self.tabs.addTab(self.profile_table, "Profile (Vertical PVIs)")
        self.tabs.addTab(self._build_surface_panel(), "Surfaces")
        center_splitter.addWidget(self.tabs)

        plot_splitter = QSplitter(Qt.Vertical)
        self.plan_vb = GripViewBox()
        self.plan_plot = pg.PlotWidget(viewBox=self.plan_vb, title="Plan View (Horizontal Alignment — Easting / Northing)")
        self.plan_vb.setAspectLocked(True)
        self.plan_plot.showGrid(x=True, y=True)
        self.plan_plot.setLabel("bottom", "Easting (m)")
        self.plan_plot.setLabel("left", "Northing (m)")

        self.prof_vb = GripViewBox()
        self.profile_plot = pg.PlotWidget(viewBox=self.prof_vb, title="Profile View (Vertical Design Grade & Parabolic Curves)")
        self.profile_plot.showGrid(x=True, y=True)
        self.profile_plot.setLabel("bottom", "Station (m)")
        self.profile_plot.setLabel("left", "Elevation (m)")

        plot_splitter.addWidget(self.plan_plot)
        plot_splitter.addWidget(self.profile_plot)
        center_splitter.addWidget(plot_splitter)
        center_splitter.setSizes([620, 860])

        outer_splitter = QSplitter(Qt.Vertical)
        outer_splitter.addWidget(center_splitter)

        diag_container = QWidget()
        diag_layout = QVBoxLayout(diag_container)
        diag_layout.setContentsMargins(0, 4, 0, 0)
        diag_bar = QHBoxLayout()
        diag_bar.addWidget(QLabel("MCP Diagnostic Log:"))
        diag_bar.addStretch()
        self.save_diag_btn = QPushButton("Save Diagnostic as File...")
        self.save_diag_btn.clicked.connect(self.save_diagnostic_to_file)
        diag_bar.addWidget(self.save_diag_btn)
        self.clear_diag_btn = QPushButton("Clear Log")
        self.clear_diag_btn.clicked.connect(lambda: self.log_box.clear())
        diag_bar.addWidget(self.clear_diag_btn)
        diag_layout.addLayout(diag_bar)
        self.log_box = QPlainTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setMaximumBlockCount(50000)
        diag_layout.addWidget(self.log_box)
        outer_splitter.addWidget(diag_container)
        outer_splitter.setSizes([700, 180])
        main_layout.addWidget(outer_splitter)

    def _build_table(self, headers: List[str]) -> QTableWidget:
        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        table.cellChanged.connect(self._on_table_edited)
        return table

    def _build_surface_panel(self) -> QWidget:
        panel = QWidget()
        lay = QVBoxLayout(panel)
        row = QHBoxLayout()
        self.sample_btn = QPushButton("Sample Surfaces along Alignment")
        self.sample_btn.setToolTip("Query all TIN surfaces in the active Open CAD Studio session and sample them along the alignment.")
        self.sample_btn.clicked.connect(self.sample_surfaces_clicked)
        row.addWidget(self.sample_btn)
        self.add_surf_btn = QPushButton("+ Add External Surface...")
        self.add_surf_btn.clicked.connect(self.add_external_surface)
        row.addWidget(self.add_surf_btn)
        self.rm_surf_btn = QPushButton("Remove Selected")
        self.rm_surf_btn.clicked.connect(self.remove_selected_surfaces)
        row.addWidget(self.rm_surf_btn)
        lay.addLayout(row)

        row2 = QHBoxLayout()
        row2.addWidget(QLabel("Sample interval (m):"))
        self.step_spin = QDoubleSpinBox()
        self.step_spin.setRange(0.05, 500.0)
        self.step_spin.setDecimals(2)
        self.step_spin.setValue(1.0)
        self.step_spin.valueChanged.connect(lambda _: self._schedule_resample())
        row2.addWidget(self.step_spin)
        row2.addStretch()
        lay.addLayout(row2)

        heads = ["Show", "Color", "Surface", "Source", "Min Z", "Max Z", "Max Cut", "Max Fill",
                 "Cut Area m²", "Fill Area m²", "Coverage %"]
        self.surface_table = QTableWidget(0, len(heads))
        self.surface_table.setHorizontalHeaderLabels(heads)
        self.surface_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.surface_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.surface_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.surface_table.itemChanged.connect(self._on_surface_item_changed)
        self.surface_table.cellDoubleClicked.connect(self._on_surface_cell_dbl)
        lay.addWidget(self.surface_table)
        note = QLabel("Cut = existing ground above Design Grade (FG); Fill = ground below FG. "
                      "Double-click a color swatch to change it. Areas are cross-section areas integrated along the alignment (m²).")
        note.setWordWrap(True)
        lay.addWidget(note)
        return panel

    def _init_plot_items(self):
        # ---- Plan
        self.plan_vb.disableAutoRange()
        self.plan_tangents = pg.PlotDataItem(pen=pg.mkPen("#607d8b", width=1, style=Qt.DashLine))
        self.plan_plot.addItem(self.plan_tangents)
        self.plan_line = pg.PlotDataItem(pen=pg.mkPen("#00e5ff", width=2))
        self.plan_grips = pg.ScatterPlotItem(symbol="o", size=12, pen=pg.mkPen(None), brush=pg.mkBrush(YELLOW))
        self.plan_tick = pg.PlotDataItem(pen=pg.mkPen(YELLOW, width=3))
        self.plan_tick_label = pg.TextItem("", color=YELLOW, anchor=(0, 1))
        for it in (self.plan_line, self.plan_grips, self.plan_tick, self.plan_tick_label):
            self.plan_plot.addItem(it)
        self.plan_grips.setZValue(10)
        self.plan_tick.setZValue(11)
        self.plan_tick_label.setZValue(12)
        self.plan_tick.setVisible(False)
        self.plan_tick_label.setVisible(False)

        # ---- Profile
        self.prof_vb.disableAutoRange()
        self.legend = self.profile_plot.addLegend(offset=(10, 10))
        self.prof_tangent = pg.PlotDataItem(pen=pg.mkPen("#90a4ae", width=1, style=Qt.DashLine))
        self.prof_fg = pg.PlotDataItem(pen=pg.mkPen("#ff4081", width=2.5), name="Design Grade (FG)")
        self.prof_grips = pg.ScatterPlotItem(symbol="t", size=13, pen=pg.mkPen(None), brush=pg.mkBrush(GREEN))
        self.prof_cursor = pg.InfiniteLine(angle=90, movable=False,
                                           pen=pg.mkPen(YELLOW, width=1, style=Qt.DashLine))
        self.prof_marker = pg.ScatterPlotItem(symbol="s", size=9, pen=pg.mkPen("#ffffff", width=1), brush=pg.mkBrush("#ff1744"))
        self.prof_cursor_label = pg.TextItem("", color=YELLOW, anchor=(0, 0))
        self.profile_plot.addItem(self.prof_tangent)
        self.profile_plot.addItem(self.prof_fg)
        self.profile_plot.addItem(self.prof_grips)
        self.profile_plot.addItem(self.prof_cursor, ignoreBounds=True)
        self.profile_plot.addItem(self.prof_marker)
        self.profile_plot.addItem(self.prof_cursor_label)
        self.prof_fg.setZValue(5)
        self.prof_grips.setZValue(10)
        self.prof_cursor.setZValue(8)
        self.prof_marker.setZValue(11)
        self.prof_cursor_label.setZValue(12)
        for it in (self.prof_cursor, self.prof_marker, self.prof_cursor_label):
            it.setVisible(False)

        # ---- Interaction wiring
        self.plan_vb.hit_test = lambda sp: self._hit_grip(self.plan_vb, [(p.easting, p.northing) for p in self.horizontal_pis], sp)
        self.plan_vb.on_drag_start = self._plan_drag_start
        self.plan_vb.on_drag = self._plan_drag
        self.plan_vb.on_drag_end = self._plan_drag_end

        self.prof_vb.hit_test = lambda sp: self._hit_grip(self.prof_vb, [(v.station, v.elevation) for v in self.vertical_pvis], sp)
        self.prof_vb.on_drag_start = self._prof_drag_start
        self.prof_vb.on_drag = self._prof_drag
        self.prof_vb.on_drag_end = self._prof_drag_end

        self.plan_plot.scene().sigMouseMoved.connect(lambda pos: self._on_mouse_moved("plan", pos))
        self.profile_plot.scene().sigMouseMoved.connect(lambda pos: self._on_mouse_moved("prof", pos))
        self.plan_plot.scene().sigMouseClicked.connect(lambda ev: self._on_scene_clicked("plan", ev))
        self.profile_plot.scene().sigMouseClicked.connect(lambda ev: self._on_scene_clicked("prof", ev))
        self.plan_vb.sigRangeChanged.connect(lambda *_: self._update_tracker())
        self.prof_vb.sigRangeChanged.connect(lambda *_: self._update_tracker())

    # ------------------------------------------------------------------ misc v25 helpers
    def _log(self, msg: str):
        self.log_box.appendPlainText(msg)
        print(msg)

    def save_diagnostic_to_file(self):
        default_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "V28-DIAGNOSTIC.txt")
        file_path, _ = QFileDialog.getSaveFileName(
            self, "Save Diagnostic Log", default_path,
            "Text Files (*.txt);;JSON Files (*.json);;All Files (*.*)",
        )
        if not file_path:
            return
        try:
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(self.log_box.toPlainText())
            self.status_label.setText(f"Saved diagnostic log to {file_path}")
        except Exception as e:
            QMessageBox.critical(self, "Save Error", f"Failed to save diagnostic file:\n{e}")

    def export_landxml_dialog(self):
        default_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ALIGNMENT_EDIT.xml")
        file_path, _ = QFileDialog.getSaveFileName(
            self, "Export LandXML 1.2 Alignment & Profile", default_path,
            "LandXML Files (*.xml);;All Files (*.*)",
        )
        if not file_path:
            return
        try:
            xml_text = build_landxml_12(
                f"AECC_ALIGNMENT_{self.alignment_handle or 'MAIN'}",
                self.horizontal_pis, self.vertical_pvis,
            )
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(xml_text)
            self.status_label.setText(f"Exported LandXML 1.2 to {file_path}")
            self._log(f"[LANDXML] Exported Plan ({len(self.horizontal_pis)} PIs) & Profile ({len(self.vertical_pvis)} PVIs) -> {file_path}")
        except Exception as e:
            QMessageBox.critical(self, "LandXML Export Error", f"Failed to export LandXML:\n{e}")

    def kill_stale_mcp_workers(self):
        try:
            ps_cmd = (
                "Get-CimInstance Win32_Process | "
                "Where-Object { $_.Name -eq 'OpenCADStudio.exe' -and $_.CommandLine -like '*--mcp*' } | "
                "ForEach-Object { Stop-Process -Id $_.ProcessId -Force; $_.ProcessId }"
            )
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                capture_output=True, text=True, timeout=8,
            )
            killed = [line.strip() for line in res.stdout.splitlines() if line.strip()]
            if killed:
                self._log(f"[CLEANUP] Terminated stale --mcp worker PID(s): {', '.join(killed)}")
            else:
                self._log("[CLEANUP] No stale --mcp worker processes found.")
        except Exception as e:
            self._log(f"[CLEANUP ERROR] {e}")
        self.refresh_sessions()

    # ------------------------------------------------------------------ tables
    def _populate_tables(self):
        recalc_horizontal_stations(self.horizontal_pis)
        recalc_vertical_grades(self.vertical_pvis)
        self._populate_plan_table()
        self._populate_profile_table()

    def _populate_plan_table(self):
        pis = self.horizontal_pis
        self.plan_table.blockSignals(True)
        self.plan_table.setRowCount(len(pis))
        for r, pi in enumerate(pis):
            tan_len = math.hypot(pis[r + 1].easting - pi.easting, pis[r + 1].northing - pi.northing) if r + 1 < len(pis) else 0.0
            defl = 0.0
            if 0 < r < len(pis) - 1:
                d = azimuth_deg(pi, pis[r + 1]) - azimuth_deg(pis[r - 1], pi)
                defl = (d + 180.0) % 360.0 - 180.0
            vals = [pi.station, pi.easting, pi.northing, pi.radius, pi.spiral_in, pi.spiral_out, tan_len, defl]
            for c, v in enumerate(vals):
                item = QTableWidgetItem(f"{v:.3f}")
                if c in (0, 6, 7):
                    item.setFlags(item.flags() & ~Qt.ItemIsEditable)
                self.plan_table.setItem(r, c, item)
        self.plan_table.blockSignals(False)

    def _populate_profile_table(self):
        self.profile_table.blockSignals(True)
        self.profile_table.setRowCount(len(self.vertical_pvis))
        for r, pvi in enumerate(self.vertical_pvis):
            vals = [pvi.station, pvi.elevation, pvi.curve_length, pvi.grade_in, pvi.grade_out]
            for c, v in enumerate(vals):
                item = QTableWidgetItem(f"{v:.3f}")
                if c in (3, 4):
                    item.setFlags(item.flags() & ~Qt.ItemIsEditable)
                self.profile_table.setItem(r, c, item)
        self.profile_table.blockSignals(False)

    def _on_table_edited(self, row: int, col: int):
        try:
            for r in range(self.plan_table.rowCount()):
                self.horizontal_pis[r] = HorizontalPI(
                    station=float(self.plan_table.item(r, 0).text()),
                    easting=float(self.plan_table.item(r, 1).text()),
                    northing=float(self.plan_table.item(r, 2).text()),
                    radius=float(self.plan_table.item(r, 3).text()),
                    spiral_in=float(self.plan_table.item(r, 4).text()),
                    spiral_out=float(self.plan_table.item(r, 5).text()),
                )
            for r in range(self.profile_table.rowCount()):
                self.vertical_pvis[r] = VerticalPVI(
                    station=float(self.profile_table.item(r, 0).text()),
                    elevation=float(self.profile_table.item(r, 1).text()),
                    curve_length=float(self.profile_table.item(r, 2).text()),
                )
            self._after_model_edit(fit=False)
        except ValueError:
            pass

    def _after_model_edit(self, fit: bool = False):
        recalc_horizontal_stations(self.horizontal_pis)
        self._sync_profile_to_alignment()
        self._populate_tables()
        self._refresh_plots()
        if fit:
            self._fit_views()
        self._update_tracker()
        self._schedule_resample()

    def _sync_profile_to_alignment(self):
        """Keep profile stationing consistent with the (possibly changed) alignment length."""
        if not self.lock_ends_chk.isChecked() or not self.vertical_pvis or not self.horizontal_pis:
            return
        total = self.horizontal_pis[-1].station
        pv = self.vertical_pvis
        pv[0].station = 0.0
        if len(pv) >= 2:
            pv[-1].station = total
            for i in range(len(pv) - 2, 0, -1):          # keep strictly increasing
                if pv[i].station >= pv[i + 1].station - 0.01:
                    pv[i].station = pv[i + 1].station - 0.01
            for i in range(1, len(pv) - 1):
                if pv[i].station <= pv[i - 1].station + 0.01:
                    pv[i].station = pv[i - 1].station + 0.01
        recalc_vertical_grades(pv)

    def add_row(self):
        if self.tabs.currentIndex() == 0:
            if len(self.horizontal_pis) >= 2:
                p1, p2 = self.horizontal_pis[-2], self.horizontal_pis[-1]
                dx = p2.easting - p1.easting
                dy = p2.northing - p1.northing
                new_pi = HorizontalPI(0.0, p2.easting + dx * 0.5, p2.northing + dy * 0.5, 50.0)
            elif self.horizontal_pis:
                p = self.horizontal_pis[-1]
                new_pi = HorizontalPI(0.0, p.easting + 50.0, p.northing, 0.0)
            else:
                new_pi = HorizontalPI(0.0, 0.0, 0.0, 0.0)
            self.horizontal_pis.append(new_pi)
        else:
            if len(self.vertical_pvis) >= 2:
                v1, v2 = self.vertical_pvis[-2], self.vertical_pvis[-1]
                ds = max(20.0, v2.station - v1.station)
                new_pvi = VerticalPVI(v2.station + ds, v2.elevation, 20.0)
            elif self.vertical_pvis:
                v = self.vertical_pvis[-1]
                new_pvi = VerticalPVI(v.station + 50.0, v.elevation, 0.0)
            else:
                new_pvi = VerticalPVI(0.0, 10.0, 0.0)
            self.vertical_pvis.append(new_pvi)
        self._after_model_edit(fit=True)

    def delete_row(self):
        if self.tabs.currentIndex() == 0:
            row = self.plan_table.currentRow()
            if 0 <= row < len(self.horizontal_pis) and len(self.horizontal_pis) > 2:
                self.horizontal_pis.pop(row)
        else:
            row = self.profile_table.currentRow()
            if 0 <= row < len(self.vertical_pvis) and len(self.vertical_pvis) > 2:
                self.vertical_pvis.pop(row)
        self._after_model_edit(fit=True)

    # ------------------------------------------------------------------ plotting
    def _set_labels(self, plot: pg.PlotWidget, pool: List[pg.TextItem], entries: List[Tuple[str, float, float]]):
        for t in pool:
            plot.removeItem(t)
        pool.clear()
        for text, x, y in entries:
            t = pg.TextItem(text, color="#ffffff", anchor=(0, 1))
            t.setPos(x, y)
            plot.addItem(t)
            pool.append(t)

    def _refresh_plots(self):
        self._refresh_plan()
        self._refresh_profile()

    def _refresh_plan(self):
        xs = [p.easting for p in self.horizontal_pis]
        ys = [p.northing for p in self.horizontal_pis]
        path = get_path(self.horizontal_pis)
        self.plan_tangents.setData(xs, ys)
        self.plan_line.setData(path["xs"], path["ys"])
        for w in path["warnings"]:
            self.status_label.setText("Geometry: " + w)
        brushes = [pg.mkBrush(ACTIVE if i == self.drag_pi else YELLOW) for i in range(len(xs))]
        self.plan_grips.setData(x=xs, y=ys, brush=brushes)
        self._set_labels(self.plan_plot, self._plan_labels,
                         [(f"PI-{i + 1} (Sta {p.station:.2f})", p.easting, p.northing)
                          for i, p in enumerate(self.horizontal_pis)])

    def _refresh_profile(self):
        pv = self.vertical_pvis
        curve_stas, curve_elevs = sample_vertical_curve(pv)
        self.prof_tangent.setData([v.station for v in pv], [v.elevation for v in pv])
        self.prof_fg.setData(curve_stas, curve_elevs)
        brushes = [pg.mkBrush(ACTIVE if i == self.drag_pvi else GREEN) for i in range(len(pv))]
        self.prof_grips.setData(x=[v.station for v in pv], y=[v.elevation for v in pv], brush=brushes)
        self._set_labels(self.profile_plot, self._prof_labels,
                         [(f"PVI-{i + 1} ({v.station:.2f}, {v.elevation:.3f}m)", v.station, v.elevation)
                          for i, v in enumerate(pv)])

    def _fit_plan(self):
        if not self.horizontal_pis:
            return
        xs = [p.easting for p in self.horizontal_pis]
        ys = [p.northing for p in self.horizontal_pis]
        if self.contour_chk.isChecked():
            for sm in self.surfaces:
                if sm.visible and len(sm.tris):
                    xs += [float(sm.tris[:, :, 0].min()), float(sm.tris[:, :, 0].max())]
                    ys += [float(sm.tris[:, :, 1].min()), float(sm.tris[:, :, 1].max())]
        span = max(max(xs) - min(xs), max(ys) - min(ys), 20.0)
        cx, cy = (max(xs) + min(xs)) / 2.0, (max(ys) + min(ys)) / 2.0
        half = span / 2.0 * 1.25
        self.plan_vb.setRange(xRange=(cx - half, cx + half), yRange=(cy - half, cy + half), padding=0)

    def _fit_profile(self):
        pv = self.vertical_pvis
        if not pv:
            return
        total = max(self.horizontal_pis[-1].station if self.horizontal_pis else 0.0, pv[-1].station, 1.0)
        zs = [v.elevation for v in pv]
        for sm in self.surfaces:
            if sm.visible and sm.elev is not None and np.isfinite(sm.elev).any():
                zs += [float(np.nanmin(sm.elev)), float(np.nanmax(sm.elev))]
        z0, z1 = min(zs), max(zs)
        pad = max((z1 - z0) * 0.1, 0.5)
        self.prof_vb.setRange(xRange=(min(0.0, pv[0].station), total), yRange=(z0 - pad, z1 + pad), padding=0.03)

    def _fit_views(self):
        self._fit_plan()
        self._fit_profile()
        self._update_tracker()

    # ------------------------------------------------------------------ grips / drag-and-drop
    def _hit_grip(self, vb: pg.ViewBox, pts: List[Tuple[float, float]], scene_pt) -> Optional[int]:
        best, best_d = None, float(GRIP_PICK_PX)
        for i, (x, y) in enumerate(pts):
            sp = vb.mapViewToScene(QPointF(x, y))
            d = math.hypot(sp.x() - scene_pt.x(), sp.y() - scene_pt.y())
            if d <= best_d:
                best, best_d = i, d
        return best

    # ---- Plan PI drag
    def _plan_drag_start(self, idx: int, down_pt):
        pi = self.horizontal_pis[idx]
        self._drag_off = (pi.easting - down_pt.x(), pi.northing - down_pt.y())
        self.drag_pi = idx
        self.track_pinned = False

    def _plan_apply(self, idx: int, pt):
        pi = self.horizontal_pis[idx]
        pi.easting = pt.x() + self._drag_off[0]
        pi.northing = pt.y() + self._drag_off[1]
        recalc_horizontal_stations(self.horizontal_pis)
        self._sync_profile_to_alignment()

    def _plan_drag(self, idx: int, pt):
        self._plan_apply(idx, pt)
        self._refresh_plan()
        self._refresh_profile()
        pi = self.horizontal_pis[idx]
        self.set_tracker(pi.station)
        tl = math.hypot(self.horizontal_pis[idx + 1].easting - pi.easting,
                        self.horizontal_pis[idx + 1].northing - pi.northing) if idx + 1 < len(self.horizontal_pis) else 0.0
        self.status_label.setText(
            f"Dragging PI-{idx + 1}:  E {pi.easting:.3f}  N {pi.northing:.3f}  |  Sta {fmt_sta(pi.station)}  |  "
            f"Tangent→next {tl:.3f} m  |  Alignment length {self.horizontal_pis[-1].station:.3f} m"
        )

    def _plan_drag_end(self, idx: int, pt):
        self._plan_apply(idx, pt)
        self.drag_pi = None
        self._populate_tables()
        self._refresh_plots()
        self._fit_profile()
        self._update_tracker()
        pi = self.horizontal_pis[idx]
        self.status_label.setText(f"PI-{idx + 1} moved to E {pi.easting:.3f}, N {pi.northing:.3f} — tables updated. Use 'Push Edit' to send to CAD.")
        self._log(f"[DRAG] PI-{idx + 1} -> E {pi.easting:.3f} N {pi.northing:.3f}; length {self.horizontal_pis[-1].station:.3f} m")
        self._schedule_resample()

    # ---- Profile PVI drag
    def _prof_drag_start(self, idx: int, down_pt):
        v = self.vertical_pvis[idx]
        self._drag_off = (v.station - down_pt.x(), v.elevation - down_pt.y())
        self.drag_pvi = idx
        self.track_pinned = False

    def _prof_apply(self, idx: int, pt):
        pv = self.vertical_pvis
        v = pv[idx]
        sta = pt.x() + self._drag_off[0]
        elev = pt.y() + self._drag_off[1]
        n = len(pv)
        if self.lock_ends_chk.isChecked() and (idx == 0 or idx == n - 1):
            sta = v.station
        else:
            lo = pv[idx - 1].station + 0.01 if idx > 0 else -float("inf")
            hi = pv[idx + 1].station - 0.01 if idx < n - 1 else float("inf")
            sta = min(max(sta, lo), hi)
        v.station, v.elevation = sta, elev
        recalc_vertical_grades(pv)

    def _prof_drag(self, idx: int, pt):
        self._prof_apply(idx, pt)
        self._refresh_profile()
        self._populate_profile_table()
        v = self.vertical_pvis[idx]
        self.set_tracker(v.station)
        txt = (f"PVI-{idx + 1}  Sta {fmt_sta(v.station)}  Elev {v.elevation:.3f} m\n"
               f"Grade In {v.grade_in:+.3f}%   Out {v.grade_out:+.3f}%")
        if self._drag_label is None:
            self._drag_label = pg.TextItem(txt, color="#ffffff", anchor=(0, 1),
                                           fill=pg.mkBrush(0, 0, 0, 200), border=pg.mkPen(ACTIVE))
            self._drag_label.setZValue(20)
            self.profile_plot.addItem(self._drag_label)
        self._drag_label.setText(txt)
        self._drag_label.setPos(v.station, v.elevation)
        self.status_label.setText(
            f"Dragging PVI-{idx + 1}:  Sta {v.station:.3f}  Elev {v.elevation:.3f} m  |  "
            f"Grade In {v.grade_in:+.3f}%  Grade Out {v.grade_out:+.3f}%"
        )

    def _prof_drag_end(self, idx: int, pt):
        self._prof_apply(idx, pt)
        self.drag_pvi = None
        if self._drag_label is not None:
            self.profile_plot.removeItem(self._drag_label)
            self._drag_label = None
        self._populate_tables()
        self._refresh_profile()
        self._update_tracker()
        v = self.vertical_pvis[idx]
        self.status_label.setText(f"PVI-{idx + 1} set to Sta {v.station:.3f}, Elev {v.elevation:.3f} m — tables updated. Use 'Push Edit' to send to CAD.")
        self._log(f"[DRAG] PVI-{idx + 1} -> Sta {v.station:.3f} Elev {v.elevation:.3f} (in {v.grade_in:+.3f}% / out {v.grade_out:+.3f}%)")
        self._schedule_resample()

    # ------------------------------------------------------------------ station tracker
    def _station_from_scene(self, which: str, scene_pos, strict: bool = False) -> Optional[float]:
        """Map a scene position over the Plan/Profile view to a station (None if not applicable)."""
        total = self.horizontal_pis[-1].station if self.horizontal_pis else 0.0
        if which == "prof":
            if not self.prof_vb.sceneBoundingRect().contains(scene_pos):
                return None
            x = self.prof_vb.mapSceneToView(scene_pos).x()
            return min(max(x, 0.0), total)
        if not self.plan_vb.sceneBoundingRect().contains(scene_pos):
            return None
        p = self.plan_vb.mapSceneToView(scene_pos)
        sta, dist = nearest_station(self.horizontal_pis, p.x(), p.y())
        px = self.plan_vb.viewPixelSize()[0]
        if px and math.isfinite(px) and dist > PLAN_HOVER_PX * px:
            return None
        return sta

    def _on_mouse_moved(self, which: str, pos):
        vb = self.plan_vb if which == "plan" else self.prof_vb
        plot = self.plan_plot if which == "plan" else self.profile_plot
        if self.drag_pi is not None or self.drag_pvi is not None:
            return
        # grab-cursor feedback
        pts = ([(p.easting, p.northing) for p in self.horizontal_pis] if which == "plan"
               else [(v.station, v.elevation) for v in self.vertical_pvis])
        over = vb.sceneBoundingRect().contains(pos) and self._hit_grip(vb, pts, pos) is not None
        if over != self._hover_cursor[which]:
            self._hover_cursor[which] = over
            plot.viewport().setCursor(Qt.OpenHandCursor if over else Qt.ArrowCursor)
        if self.track_pinned:
            return
        sta = self._station_from_scene(which, pos)
        if sta is not None:
            self.set_tracker(sta)

    def _on_scene_clicked(self, which: str, ev):
        if ev.button() != Qt.LeftButton:
            return
        if ev.double():
            self.release_tracker()
            return
        vb = self.plan_vb if which == "plan" else self.prof_vb
        pos = ev.scenePos()
        if not vb.sceneBoundingRect().contains(pos):
            return
        pts = ([(p.easting, p.northing) for p in self.horizontal_pis] if which == "plan"
               else [(v.station, v.elevation) for v in self.vertical_pvis])
        if self._hit_grip(vb, pts, pos) is not None:
            return
        sta = self._station_from_scene(which, pos)
        if sta is not None:
            self.track_pinned = True
            self.set_tracker(sta)

    def release_tracker(self):
        self.track_pinned = False
        self._update_tracker()

    def keyPressEvent(self, ev):
        if ev.key() == Qt.Key_Escape:
            self.release_tracker()
            return
        super().keyPressEvent(ev)

    def set_tracker(self, sta: float):
        if not self.horizontal_pis:
            return
        total = self.horizontal_pis[-1].station
        self.track_sta = min(max(sta, 0.0), total)
        self._update_tracker()

    def _plan_pixel(self) -> float:
        px = self.plan_vb.viewPixelSize()[0]
        if px and math.isfinite(px) and px > 0:
            return px
        (x0, x1), _ = self.plan_vb.viewRange()
        return max((x1 - x0) / 600.0, 1e-6)

    def _update_tracker(self):
        sta = self.track_sta
        items_prof = (self.prof_cursor, self.prof_marker, self.prof_cursor_label)
        if sta is None or not self.horizontal_pis:
            self.plan_tick.setVisible(False)
            self.plan_tick_label.setVisible(False)
            for it in items_prof:
                it.setVisible(False)
            return
        x, y, tx, ty = plan_point_at(self.horizontal_pis, sta)
        half = 14.0 * self._plan_pixel()
        nx, ny = -ty, tx
        self.plan_tick.setData([x - nx * half, x + nx * half], [y - ny * half, y + ny * half])
        self.plan_tick_label.setText(f"Sta {fmt_sta(sta)}")
        self.plan_tick_label.setPos(x + nx * half, y + ny * half)
        self.plan_tick.setVisible(True)
        self.plan_tick_label.setVisible(True)

        fg = design_elev_at(self.vertical_pvis, sta)
        self.prof_cursor.setValue(sta)
        self.prof_cursor.setVisible(True)
        if math.isfinite(fg):
            self.prof_marker.setData([sta], [fg])
            self.prof_marker.setVisible(True)
        else:
            self.prof_marker.setVisible(False)
        self.prof_cursor_label.setText(f"Sta {fmt_sta(sta)}")
        self.prof_cursor_label.setPos(sta, self.prof_vb.viewRange()[1][1])
        self.prof_cursor_label.setVisible(True)

        txt = f"Sta {fmt_sta(sta)}{' [pinned]' if self.track_pinned else ''} | E {x:.3f}  N {y:.3f} | FG {fg:.3f}" if math.isfinite(fg) \
            else f"Sta {fmt_sta(sta)}{' [pinned]' if self.track_pinned else ''} | E {x:.3f}  N {y:.3f} | FG —"
        for sm in self.surfaces:
            if not sm.visible or sm.sta is None or sm.elev is None:
                continue
            ok = np.isfinite(sm.elev)
            if not ok.any():
                continue
            eg = float(np.interp(sta, sm.sta[ok], sm.elev[ok])) if (sm.sta[ok][0] - 1e-6 <= sta <= sm.sta[ok][-1] + 1e-6) else float("nan")
            if math.isfinite(eg) and math.isfinite(fg):
                d = eg - fg
                txt += f" | {sm.name}: {eg:.3f} ({'CUT' if d > 0 else 'FILL'} {abs(d):.3f})"
            elif math.isfinite(eg):
                txt += f" | {sm.name}: {eg:.3f}"
            else:
                txt += f" | {sm.name}: —"
        self.track_label.setText(txt)

    # ------------------------------------------------------------------ surfaces
    def _next_color(self) -> str:
        c = SURFACE_PALETTE[self._palette_idx % len(SURFACE_PALETTE)]
        self._palette_idx += 1
        return c

    def _schedule_resample(self):
        if self.surfaces:
            self._resample_timer.start()

    def sample_surfaces_clicked(self):
        sid = self._selected_session_id()
        if not sid:
            self._log("[SURFACES] No active session selected — re-sampling external surfaces only.")
            self._sample_all_surfaces()
            if not self.surfaces:
                QMessageBox.information(self, "Sample Surfaces",
                                        "Select an active Open CAD Studio session, or use '+ Add External Surface...'.")
            return
        self.status_label.setText(f"Querying TIN surfaces in session {sid[:8]}...")
        self._start_worker("SURFACES", {"session_id": sid})

    def add_external_surface(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Add External TIN Surface", "",
            "Surfaces (*.xml *.landxml *.dxf *.csv *.txt *.xyz *.pts);;All Files (*.*)",
        )
        added = 0
        for p in paths:
            try:
                for sm in load_surface_file(p):
                    sm.color = self._next_color()
                    self.surfaces.append(sm)
                    added += 1
                    self._log(f"[SURFACES] Loaded external '{sm.name}' — {len(sm.tris)} triangles from {p}")
            except Exception as e:
                self._log(f"[SURFACES ERROR] {p}: {e}")
                QMessageBox.warning(self, "Surface Load Error", f"{os.path.basename(p)}:\n{e}")
        if added:
            self._sample_all_surfaces()
            self._fit_views()

    def remove_selected_surfaces(self):
        rows = sorted({i.row() for i in self.surface_table.selectionModel().selectedRows()}, reverse=True)
        for r in rows:
            if 0 <= r < len(self.surfaces):
                self._log(f"[SURFACES] Removed '{self.surfaces[r].name}'")
                self.surfaces.pop(r)
        self._rebuild_surface_plot()
        self._populate_surface_table()
        self._update_tracker()

    def _sample_all_surfaces(self):
        if not self.horizontal_pis:
            return
        recalc_horizontal_stations(self.horizontal_pis)
        total = self.horizontal_pis[-1].station
        if not self.surfaces or total <= 0:
            self._rebuild_surface_plot()
            self._populate_surface_table()
            return
        step = max(self.step_spin.value(), 0.05)
        stas = np.arange(0.0, total, step)
        if len(stas) == 0 or stas[-1] < total - 1e-9:
            stas = np.append(stas, total)
        pts = np.array([plan_point_at(self.horizontal_pis, float(s))[:2] for s in stas])
        defs = vertical_curve_defs(self.vertical_pvis)
        fg = np.array([design_elev_at(self.vertical_pvis, float(s), defs) for s in stas])
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            for sm in self.surfaces:
                grid = sm.grid()
                sm.sta = stas
                sm.elev = np.array([grid.z_at(float(x), float(y)) for x, y in pts])
                sm.stats = compute_surface_stats(stas, sm.elev, fg)
                self._log(f"[SURFACES] '{sm.name}': {len(stas)} stations @ {step:g} m, "
                          f"coverage {sm.stats['coverage']:.0f}%, Z {sm.stats['zmin']:.3f}…{sm.stats['zmax']:.3f}")
        finally:
            QApplication.restoreOverrideCursor()
        self._rebuild_surface_plot()
        self._populate_surface_table()
        self._update_tracker()
        self.status_label.setText(f"Sampled {len(self.surfaces)} surface(s) along {total:.2f} m of alignment.")

    def _rebuild_surface_plot(self):
        self._rebuild_contours()
        for c in self._surface_curves:
            self.profile_plot.removeItem(c)
        self._surface_curves.clear()
        for sm in self.surfaces:
            if not sm.visible or sm.sta is None or sm.elev is None:
                continue
            c = pg.PlotDataItem(sm.sta, sm.elev, pen=pg.mkPen(sm.color, width=1.8), name=sm.name, connect="finite")
            c.setZValue(3)
            self.profile_plot.addItem(c)
            self._surface_curves.append(c)

    def _populate_surface_table(self):
        t = self.surface_table
        t.blockSignals(True)
        t.setRowCount(len(self.surfaces))

        def f(v: float) -> str:
            return "—" if v is None or not math.isfinite(v) else f"{v:.3f}"

        for r, sm in enumerate(self.surfaces):
            chk = QTableWidgetItem()
            chk.setFlags((chk.flags() | Qt.ItemIsUserCheckable) & ~Qt.ItemIsEditable)
            chk.setCheckState(Qt.Checked if sm.visible else Qt.Unchecked)
            t.setItem(r, 0, chk)
            sw = QTableWidgetItem("")
            sw.setBackground(QColor(sm.color))
            sw.setFlags(sw.flags() & ~Qt.ItemIsEditable)
            t.setItem(r, 1, sw)
            st = sm.stats or {}
            cells = [sm.name, sm.source, f(st.get("zmin")), f(st.get("zmax")), f(st.get("max_cut")),
                     f(st.get("max_fill")), f(st.get("cut_area")), f(st.get("fill_area")),
                     f"{st.get('coverage', 0.0):.0f}"]
            for c, txt in enumerate(cells, start=2):
                it = QTableWidgetItem(txt)
                it.setFlags(it.flags() & ~Qt.ItemIsEditable)
                if c == 2:
                    it.setToolTip(f"{sm.detail}\n{len(sm.tris)} triangles")
                t.setItem(r, c, it)
        t.blockSignals(False)

    def _on_surface_item_changed(self, item: QTableWidgetItem):
        if item.column() != 0 or not (0 <= item.row() < len(self.surfaces)):
            return
        self.surfaces[item.row()].visible = item.checkState() == Qt.Checked
        self._rebuild_surface_plot()
        self._update_tracker()

    def _on_surface_cell_dbl(self, row: int, col: int):
        if col != 1 or not (0 <= row < len(self.surfaces)):
            return
        c = QColorDialog.getColor(QColor(self.surfaces[row].color), self, "Surface Color")
        if c.isValid():
            self.surfaces[row].color = c.name()
            self._rebuild_surface_plot()
            self._populate_surface_table()

    # ------------------------------------------------------------------ plan contours
    def _update_major_label(self):
        self.major_lbl.setText(f"Major = 5× = {self.minor_spin.value() * 5:g} m")

    def _clear_contours(self):
        for it in self._contour_items:
            self.plan_plot.removeItem(it)
        for it in self._contour_labels:
            self.plan_plot.removeItem(it)
        self._contour_items.clear()
        self._contour_labels.clear()

    def _rebuild_contours(self):
        self._clear_contours()
        if not self.contour_chk.isChecked():
            return
        minor = self.minor_spin.value()
        major_every = 5
        drawn = 0
        for sm in self.surfaces:
            if not sm.visible or len(sm.tris) == 0:
                continue
            z = sm.tris[:, :, 2]
            levels = contour_levels(float(z.min()), float(z.max()), minor)
            if len(levels) > 600:
                self._log(f"[CONTOURS] '{sm.name}': {len(levels)} levels — increase the minor interval (limit 600).")
                self.status_label.setText(f"Contours skipped for '{sm.name}': {len(levels)} levels; increase minor interval.")
                continue
            minor_xy: List[np.ndarray] = []
            major_xy: List[np.ndarray] = []
            labels: List[Tuple[float, float, float]] = []
            for lv in levels:
                seg = contour_segments(sm.tris, lv)
                if len(seg) == 0:
                    continue
                is_major = int(round(lv / minor)) % major_every == 0
                (major_xy if is_major else minor_xy).append(seg.reshape(-1, 2))
                if is_major:
                    mid = seg[len(seg) // 2]
                    labels.append((lv, float((mid[0, 0] + mid[1, 0]) / 2), float((mid[0, 1] + mid[1, 1]) / 2)))
            col = QColor(sm.color)
            for arrs, width, alpha in ((minor_xy, 1, 140), (major_xy, 2.2, 255)):
                if not arrs:
                    continue
                xy = np.concatenate(arrs, axis=0)
                pen = pg.mkPen(QColor(col.red(), col.green(), col.blue(), alpha), width=width)
                it = pg.PlotDataItem(xy[:, 0], xy[:, 1], pen=pen, connect="pairs")
                it.setZValue(1 if width == 1 else 2)
                self.plan_plot.addItem(it)
                self._contour_items.append(it)
                drawn += len(xy) // 2
            for lv, x, y in labels[:80]:
                t = pg.TextItem(f"{lv:g}", color=sm.color, anchor=(0.5, 0.5),
                                fill=pg.mkBrush(0, 0, 0, 150))
                t.setPos(x, y)
                t.setZValue(3)
                self.plan_plot.addItem(t)
                self._contour_labels.append(t)
        if drawn:
            self.status_label.setText(f"Contours: minor {minor:g} m, major {minor * 5:g} m ({drawn} segments).")

    # ------------------------------------------------------------------ MCP plumbing
    def _start_worker(self, tag: str, payload: Dict[str, Any]):
        if self.active_worker is not None and self.active_worker.isRunning():
            self.status_label.setText("Plugin worker is busy — wait a moment.")
            return
        worker = PluginIPCWorker(self.ipc_port, tag, payload)
        worker.progress_msg.connect(self._log)
        worker.result_ready.connect(self._on_worker_result)
        worker.error_occurred.connect(self._on_worker_error)
        self.active_worker = worker
        worker.start()

    def refresh_sessions(self):
        if self.ipc_port > 0:
            self.load_from_cad()

    def _selected_session_id(self) -> Optional[str]:
        if self.ipc_port > 0:
            return "plugin-active-session"
        idx = self.session_combo.currentIndex()
        if 0 <= idx < len(self.sessions):
            return self.sessions[idx].get("session_id")
        return None

    def _start_worker(self, tag: str, payload: Dict[str, Any]):
        if self.active_worker is not None and self.active_worker.isRunning():
            self.status_label.setText("Plugin worker is busy — wait a moment.")
            return
        worker = PluginIPCWorker(self.ipc_port, tag, payload)
        worker.progress_msg.connect(self._log)
        worker.result_ready.connect(self._on_worker_result)
        worker.error_occurred.connect(self._on_worker_error)
        self.active_worker = worker
        worker.start()


    def load_from_cad(self):
        sid = self._selected_session_id()
        if not sid:
            QMessageBox.warning(self, "No Active Session", "Select an active Open CAD Studio session first.")
            return
        self.status_label.setText(f"Loading AECC_ALIGNMENT from session {sid[:8]}...")
        self._start_worker("LOAD", {"session_id": sid})

    def discover_api(self):
        sid = self._selected_session_id()
        if not sid:
            QMessageBox.warning(self, "No Active Session", "Select an active Open CAD Studio session first.")
            return
        self.status_label.setText("Listing all OCS commands and reading civil/alignment manifests...")
        self._start_worker("DISCOVER", {"session_id": sid, "alignment_handle": self.alignment_handle,
                                        "profile_handle": self.profile_handle})

    def push_to_cad(self):
        sid = self._selected_session_id()
        if not sid:
            QMessageBox.warning(self, "No Active Session", "Select an active Open CAD Studio session first.")
            return
        if len(self.horizontal_pis) < 2:
            return
        has_profile = len(self.vertical_pvis) >= 2
        ans = QMessageBox.question(
            self, "Push to OCS",
            "This creates a NEW AECC_ALIGNMENT"
            + (" and AECC_PROFILE" if has_profile else "")
            + " in OCS from the PIs"
            + (" and PVIs" if has_profile else "")
            + " shown here (one undo step).\n\nThe original alignment is NOT changed or erased — "
              "check the new one, then erase the original in OCS.\n\nContinue?",
        )
        if ans != QMessageBox.Yes:
            return
        name = f"{self.alignment_name} (edited)" if getattr(self, "alignment_name", None) else None
        self.status_label.setText("Creating alignment in OCS (civil_alignment_write)...")
        self._start_worker("PUSH", {
            "session_id": sid, "name": name,
            "horizontal_pis": [vars(p) for p in self.horizontal_pis],
            "vertical_pvis": [vars(v) for v in self.vertical_pvis],
        })

    def _on_worker_error(self, tag: str, err_msg: str):
        self.status_label.setText(f"[{tag} ERROR] {err_msg}")
        self._log(f"[{tag} ERROR] {err_msg}")
        
    def push_contours_to_cad(self):
        if not self.surfaces:
            self._log("[CONTOURS] No surfaces loaded to export.")
            return

        def stitch_segments(segs: np.ndarray, tol: float = 1e-4) -> List[List[Tuple[float, float]]]:
            if len(segs) == 0:
                return []
            scale = 1.0 / tol
            adj: Dict[Tuple[int, int], List[Tuple[int, int]]] = {}
            pts_list: List[Tuple[Tuple[float, float], Tuple[float, float]]] = []
            for idx, seg in enumerate(segs):
                p0 = (float(seg[0, 0]), float(seg[0, 1]))
                p1 = (float(seg[1, 0]), float(seg[1, 1]))
                pts_list.append((p0, p1))
                k0 = (int(round(p0[0] * scale)), int(round(p0[1] * scale)))
                k1 = (int(round(p1[0] * scale)), int(round(p1[1] * scale)))
                adj.setdefault(k0, []).append((idx, 0))
                adj.setdefault(k1, []).append((idx, 1))

            used = [False] * len(pts_list)
            chains: List[List[Tuple[float, float]]] = []
            for start_idx in range(len(pts_list)):
                if used[start_idx]:
                    continue
                used[start_idx] = True
                p0, p1 = pts_list[start_idx]
                chain = [p0, p1]
                # Extend forward
                while True:
                    tail = chain[-1]
                    kt = (int(round(tail[0] * scale)), int(round(tail[1] * scale)))
                    nxt = next(((i, end) for i, end in adj.get(kt, []) if not used[i]), None)
                    if nxt is None:
                        break
                    i, end = nxt
                    used[i] = True
                    a, b = pts_list[i]
                    chain.append(b if end == 0 else a)
                # Extend backward
                while True:
                    head = chain[0]
                    kh = (int(round(head[0] * scale)), int(round(head[1] * scale)))
                    prv = next(((i, end) for i, end in adj.get(kh, []) if not used[i]), None)
                    if prv is None:
                        break
                    i, end = prv
                    used[i] = True
                    a, b = pts_list[i]
                    chain.insert(0, b if end == 0 else a)
                chains.append(chain)
            return chains

        minor = float(self.minor_spin.value())
        major_every = 5
        payload_contours: List[Dict[str, Any]] = []

        for sm in self.surfaces:
            if not sm.visible or len(sm.tris) == 0:
                continue
            z = sm.tris[:, :, 2]
            levels = contour_levels(float(z.min()), float(z.max()), minor)
            if len(levels) > 600:
                self._log(f"[CONTOURS] '{sm.name}': {len(levels)} levels exceeds 600 limit — increase minor interval.")
                continue
            safe_name = "".join(ch if ch.isalnum() or ch in ("_", "-") else "_" for ch in sm.name)
            for lv in levels:
                segs = contour_segments(sm.tris, lv)
                if len(segs) == 0:
                    continue
                is_major = int(round(lv / minor)) % major_every == 0
                MAX_PTS_PER_ITEM = 800
                for poly in stitch_segments(segs):
                    if len(poly) < 2:
                        continue
                    closed = (
                        len(poly) >= 3
                        and math.hypot(poly[0][0] - poly[-1][0], poly[0][1] - poly[-1][1]) < 1e-4
                    )
                    pts = [[round(p[0], 4), round(p[1], 4)] for p in (poly[:-1] if closed else poly)]
                    if len(pts) < 2:
                        continue

                    if len(pts) <= MAX_PTS_PER_ITEM:
                        payload_contours.append({
                            "elevation": round(float(lv), 4),
                            "major": is_major,
                            "layer": f"{safe_name}_MAJR" if is_major else f"{safe_name}_MINR",
                            "closed": closed,
                            "points": pts,
                        })
                    else:
                        # Split oversized polylines into overlapping 800-vertex segments to stay under OCS's 64 KB item limit
                        if closed:
                            pts = pts + [pts[0]]
                        step = MAX_PTS_PER_ITEM - 1
                        for start in range(0, len(pts) - 1, step):
                            chunk = pts[start : start + MAX_PTS_PER_ITEM]
                            if len(chunk) >= 2:
                                payload_contours.append({
                                    "elevation": round(float(lv), 4),
                                    "major": is_major,
                                    "layer": f"{safe_name}_MAJR" if is_major else f"{safe_name}_MINR",
                                    "closed": False,
                                    "points": chunk,
                                })


        if not payload_contours:
            self._log("[CONTOURS] No contour polylines generated at current interval.")
            return

        self.status_label.setText(f"Writing {len(payload_contours)} contour polylines to OpenCADStudio...")
        self._start_worker("WRITE_CONTOURS", {"contours": payload_contours})

    def _on_worker_result(self, tag: str, data: Any):
        if tag == "SESSIONS":
            sessions = data if isinstance(data, list) else data.get("sessions", []) if isinstance(data, dict) else []
            self.sessions = sessions
            self.session_combo.clear()
            for s in sessions:
                sid = s.get("session_id", "")
                docs = s.get("documents", [])
                active_doc = next((d for d in docs if not d.get("start")), docs[0] if docs else {})
                doc_label = active_doc.get("path") or active_doc.get("title") or "Untitled"
                self.session_combo.addItem(f"{os.path.basename(str(doc_label))} [{sid[:8]}]")
            self._log(f"[SESSIONS] Found {len(sessions)} active session(s).")
            self.status_label.setText(f"Connected: {len(sessions)} active Open CAD Studio session(s).")
            return

        if tag == "LOAD":
            self._log("=== V28 LOAD DIAGNOSTIC ===")
            self._log(json.dumps(data, indent=2)[:12000])

            if isinstance(data, dict):
                self.alignment_handle = data.get("alignment_handle") or self.alignment_handle
                self.profile_handle = data.get("profile_handle") or self.profile_handle

                ca = data.get("civil_alignment")
                native_ok = False
                if isinstance(ca, dict) and ca.get("ok") and len(ca.get("pis", [])) >= 2:
                    self.horizontal_pis = [
                        HorizontalPI(float(p.get("station", 0.0)), float(p["x"]), float(p["y"]),
                                     float(p.get("radius", 0.0)), float(p.get("spiral_in", 0.0)),
                                     float(p.get("spiral_out", 0.0)))
                        for p in ca["pis"]
                    ]
                    recalc_horizontal_stations(self.horizontal_pis)
                    prof = ca.get("profile") or {}
                    pv = prof.get("pvis") or []
                    if len(pv) >= 2:
                        self.vertical_pvis = [
                            VerticalPVI(float(v["station"]), float(v["elevation"]), float(v.get("curve_length", 0.0)))
                            for v in pv
                        ]
                        recalc_vertical_grades(self.vertical_pvis)
                    native_ok = True
                    self.alignment_name = ca.get("name")
                    if len(pv) < 2:
                        self._log("[LOAD] This drawing has no AECC_PROFILE for the alignment — keeping the profile "
                                  "currently in the editor (edit/drag PVIs here).")
                    self._log(f"[LOAD] Native alignment '{ca.get('name')}': {len(ca['pis'])} PIs, "
                              f"{len(pv)} PVIs, length {ca.get('length', 0):.3f} m (from civil_alignment).")
                elif isinstance(ca, dict) and not ca.get("ok"):
                    self._log(f"[LOAD] civil_alignment refused: {ca.get('error')}")
                elif data.get("civil_alignment_err"):
                    self._log("[LOAD] civil_alignment op unavailable in this OCS build — using the polyline fallback. "
                              f"({str(data['civil_alignment_err'])[:160]})")

                polys = [] if native_ok else data.get("type_Polyline", {}).get("entities", [])
                if polys:
                    self.polyline_handle = polys[0].get("handle")
                    verts = polys[0].get("vertices", [])
                    if len(verts) >= 2:
                        self.horizontal_pis = [
                            HorizontalPI(0.0, float(v[0]), float(v[1]), 0.0)
                            for v in verts
                        ]
                        recalc_horizontal_stations(self.horizontal_pis)
                        if len(self.vertical_pvis) >= 2:
                            total_len = self.horizontal_pis[-1].station
                            self.vertical_pvis[-1].station = total_len
                            if len(self.vertical_pvis) == 3:
                                self.vertical_pvis[1].station = total_len * 0.5

                self._after_model_edit(fit=True)
                self.status_label.setText(
                    f"Loaded AECC_ALIGNMENT handle={self.alignment_handle} ({len(self.horizontal_pis)} PIs, {len(self.vertical_pvis)} PVIs)"
                )
            return

        if tag == "SURFACES":
            self._log("=== V28 SURFACE QUERY DIAGNOSTIC ===")
            self._log(json.dumps(data, indent=2, default=str)[:12000])
            new_surfs, notes = cad_surfaces_from_data(data if isinstance(data, dict) else {})
            for n in notes:
                self._log(f"[SURFACES NOTE] {n}")
            self.surfaces = [s for s in self.surfaces if s.source != "CAD"]
            for s in new_surfs:
                s.color = self._next_color()
                self.surfaces.append(s)
                self._log(f"[SURFACES] CAD surface '{s.name}' — {len(s.tris)} triangles ({s.detail})")
                
            if not new_surfs:
                self.status_label.setText("No TIN surfaces with usable triangle data found in the session "
                                          "(see diagnostic log) — use '+ Add External Surface...'.")
            self._sample_all_surfaces()
            self._fit_views()
            self.tabs.setCurrentIndex(2)
            return

        if tag == "DISCOVER":
            self._log("=== V28 API DISCOVERY ===")
            self._log(json.dumps(data, indent=2, default=str))
            self.status_label.setText("API discovery done — click 'Save Diagnostic as File...' and send it.")
            return

        if tag == "PUSH":
            self._log("=== V28 PUSH DIAGNOSTIC ===")
            self._log(json.dumps(data, indent=2))
            d = data if isinstance(data, dict) else {}
            resp = d.get("response") if isinstance(d.get("response"), dict) else {}
            err = d.get("error") or (resp.get("error") if resp.get("ok") is False else None)
            if not err and isinstance(resp.get("raw_text"), str) and not resp.get("alignment"):
                err = resp["raw_text"]                      # e.g. "Unknown mutation operation: ..."
            if err:
                hint = ""
                if "Unknown mutation operation" in str(err) or "Unknown op" in str(err):
                    try:
                        import datetime
                        st = os.stat(OCS_EXE)
                        built = datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
                        info = f"{OCS_EXE} (last built {built})"
                    except Exception:
                        info = f"{OCS_EXE} (not found!)"
                    hint = " — the MCP bridge exe has no civil_alignment_write op."
                    self._log("[PUSH] OCS refused the op before running it. The bridge this tool spawns is:\n"
                              f"        {info}\n"
                              "        That exe must be the one you rebuilt with the civil_alignment_write patch "
                              "(cargo build --release), and OpenCADStudio must be restarted from it.")
                self.status_label.setText(f"Push failed: {str(err)[:120]}{hint}")
            else:
                al = resp.get("alignment") or {}
                pr = resp.get("profile") or {}
                if al.get("handle"):
                    self.alignment_handle = al["handle"]
                    self.alignment_name = al.get("name")
                    msg = f"Created alignment '{al.get('name')}' [{al['handle']}]"
                    if pr.get("handle"):
                        msg += f" + profile '{pr.get('name')}' [{pr['handle']}]"
                    elif resp.get("profile_error"):
                        msg += f" — profile NOT created: {resp['profile_error']}"
                    self.status_label.setText(msg + ". Original unchanged — erase it in OCS once checked.")
                else:
                    self.status_label.setText("Push finished but OCS returned no alignment handle — see V28 PUSH DIAGNOSTIC.")
        elif tag == "WRITE_CONTOURS":
            count = data.get("created", 0) if isinstance(data, dict) else 0
            self.status_label.setText(f"Wrote {count} contour polylines to OpenCADStudio.")
            self._log(f"[CONTOURS] Created {count} elevated LwPolyline entities in CAD.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--ipc-port", type=int, default=0)
    args, qt_args = parser.parse_known_args()

    app = QApplication([sys.argv[0]] + qt_args)
    window = AlignmentEditorWindow(ipc_port=args.ipc_port)
    window.show()
    sys.exit(app.exec())
