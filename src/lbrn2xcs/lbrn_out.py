"""Writer for LightBurn ``.lbrn2`` project files: the inverse of :mod:`lbrn`.

Every model :class:`~lbrn2xcs.model.Shape` becomes one ``Type="Path"`` shape with
its own ``VertList``/``PrimList`` and an identity ``XForm``; the geometry is
already in world space, in the same Y-up millimetre frame LightBurn files use,
so coordinates go across untouched.

Layers are written as ``CutSetting`` blocks. LightBurn colours a layer by its
index, so a layer whose colour is not that index's palette colour keeps its
name but not its colour. Power and speed use the layer's own values when it
has them, and a deliberately low placeholder otherwise, so a file converted
from artwork never fires at a power nobody chose.
"""

from __future__ import annotations

from pathlib import Path
from xml.sax.saxutils import escape

from .model import Contour, Layer, Project, Shape

PLACEHOLDER_POWER = 10.0
PLACEHOLDER_SPEED = 100.0
CLOSE_TOLERANCE = 1e-9


def _num(v: float) -> str:
    return f"{v:.4f}".rstrip("0").rstrip(".") or "0"


def _attr(value: str) -> str:
    return '"' + escape(value, {'"': "&quot;"}) + '"'


class _Vert:
    __slots__ = ("c0", "c1", "p")

    def __init__(self, p: tuple[float, float]):
        self.p = p
        self.c0: tuple[float, float] | None = None
        self.c1: tuple[float, float] | None = None

    def text(self) -> str:
        out = f"V{_num(self.p[0])} {_num(self.p[1])}"
        # A missing handle is written as the lone `x1` LightBurn itself uses.
        if self.c0:
            out += f"c0x{_num(self.c0[0])}c0y{_num(self.c0[1])}"
        else:
            out += "c0x1"
        if self.c1:
            out += f"c1x{_num(self.c1[0])}c1y{_num(self.c1[1])}"
        else:
            out += "c1x1"
        return out


def _same(a: tuple[float, float], b: tuple[float, float]) -> bool:
    return abs(a[0] - b[0]) < CLOSE_TOLERANCE and abs(a[1] - b[1]) < CLOSE_TOLERANCE


def _wire(contour: Contour, verts: list[_Vert], prims: list[str]) -> None:
    """Append *contour* to *verts*/*prims* (indices continue from what's there)."""
    if not contour.segments:
        return
    base = len(verts)
    verts.append(_Vert(contour.start))
    last = base
    for n, seg in enumerate(contour.segments):
        final = n == len(contour.segments) - 1
        # A closing segment lands on the first vertex, as LightBurn's own saves do;
        # the parser also recognises a close by coordinates, so either reads back.
        if contour.closed and final and _same(seg.end, contour.start):
            target = base
        else:
            target = len(verts)
            verts.append(_Vert(seg.end))
        if seg.kind == "C" and seg.c1 and seg.c2:
            verts[last].c0 = seg.c1
            verts[target].c1 = seg.c2
            prims.append(f"B{last} {target}")
        else:
            prims.append(f"L{last} {target}")
        last = target
    if contour.closed and last != base:
        prims.append(f"L{last} {base}")


def _shape_xml(shape: Shape, shape_id: int) -> list[str]:
    verts: list[_Vert] = []
    prims: list[str] = []
    for contour in shape.contours:
        _wire(contour, verts, prims)
    if not prims:
        return []
    return [
        f'    <Shape Type="Path" CutIndex="{shape.cut_index}" VertID="{shape_id}" '
        f'PrimID="{shape_id}">',
        "        <XForm>1 0 0 1 0 0</XForm>",
        f"        <VertList>{''.join(v.text() for v in verts)}</VertList>",
        f"        <PrimList>{''.join(prims)}</PrimList>",
        "    </Shape>",
    ]


def _cut_setting(layer: Layer) -> list[str]:
    kind = "Scan" if layer.kind == "Scan" else "Cut"
    power = layer.max_power if layer.max_power is not None else PLACEHOLDER_POWER
    speed = layer.speed if layer.speed is not None else PLACEHOLDER_SPEED
    lines = [
        f'    <CutSetting type="{kind}">',
        f'        <index Value="{layer.index}"/>',
        f"        <name Value={_attr(layer.display_name)}/>",
        f'        <maxPower Value="{_num(power)}"/>',
        f'        <maxPower2 Value="{_num(power)}"/>',
        f'        <speed Value="{_num(speed)}"/>',
        f'        <priority Value="{layer.priority or layer.index}"/>',
    ]
    if layer.num_passes != 1:
        lines.append(f'        <numPasses Value="{layer.num_passes}"/>')
    if kind == "Scan" and layer.interval:
        lines.append(f'        <interval Value="{_num(layer.interval)}"/>')
    if not layer.output:
        lines.append('        <doOutput Value="0"/>')
    if layer.hidden:
        lines.append('        <hide Value="1"/>')
    lines.append("    </CutSetting>")
    return lines


def project_to_lbrn2(project: Project, *, title: str = "") -> str:
    out = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<LightBurnProject AppVersion="1.4.00" FormatVersion="1" MaterialHeight="0" '
        'MirrorX="False" MirrorY="False">',
    ]
    for layer in project.used_layers():
        out += _cut_setting(layer)
    shape_id = 0
    for shape in project.shapes:
        xml = _shape_xml(shape, shape_id)
        if xml:
            out += xml
            shape_id += 1
    note = (f"Converted from {title}" if title else "Converted") + " by lbrn2xcs."
    note += " Set power and speed for your material."
    out += [
        f'    <Notes ShowOnLoad="0" Notes={_attr(note)}/>',
        "</LightBurnProject>",
        "",
    ]
    return "\n".join(out)


def write_lbrn2(project: Project, path: Path, *, title: str = "") -> Path:
    path.write_text(project_to_lbrn2(project, title=title), encoding="utf-8")
    return path
