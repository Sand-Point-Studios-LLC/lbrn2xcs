"""Reader for SVG artwork: turns an ``.svg`` into the shared :class:`Project`.

SVG has no layers, so layers are made the way LightBurn and XCS make them: by
colour. Every distinct stroke colour becomes one layer (a colour that is
exactly one of LightBurn's 30 palette colours takes that index, so SVGs written
by this tool, and by StrataBurn, round-trip onto C00-C29). A shape with no
stroke is read by its fill colour instead and its layer becomes a fill
(``Scan``) layer, so filled lettering engraves rather than being cut round.

Geometry comes out in Y-up millimetres with the origin at the bottom-left of
the SVG canvas, which is the frame every writer in this package expects.

Handled: ``path``, ``rect`` (with rounded corners), ``circle``, ``ellipse``,
``line``, ``polyline``, ``polygon``, ``g``, ``use``, every SVG transform, and
presentation attributes, ``style=""`` and simple ``<style>`` rules (tag, ``.class``
and ``#id`` selectors, which is what Illustrator and Inkscape emit).

Not converted, and counted in ``Project.skipped`` so the caller can say so:
``text`` (convert it to outlines first), ``image``, and shapes with no visible
paint. Gradients and patterns are ignored: the shape is kept and takes its flat
colour, if it has one. Clip paths and masks are also ignored, so clipped art is
drawn whole, and the count says so.
"""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from .model import IDENTITY, Contour, Layer, Matrix, Project, Segment, Shape, mat_mul
from .palette import LIGHTBURN_COLORS
from .svg_path import parse_path_data

KAPPA = 4.0 / 3.0 * (math.sqrt(2.0) - 1.0)

MM_PER = {
    "mm": 1.0,
    "cm": 10.0,
    "in": 25.4,
    "pt": 25.4 / 72.0,
    "pc": 25.4 / 6.0,
    "px": 25.4 / 96.0,
    "": 25.4 / 96.0,
}

_LENGTH = re.compile(r"^\s*(-?(?:\d*\.\d+|\d+\.?)(?:[eE][-+]?\d+)?)\s*([a-z%]*)\s*$")
_TRANSFORM = re.compile(r"(matrix|translate|scale|rotate|skewX|skewY)\s*\(([^)]*)\)")
_NUMBER = re.compile(r"-?(?:\d*\.\d+|\d+\.?)(?:[eE][-+]?\d+)?")
_RGB = re.compile(r"rgba?\(([^)]*)\)", re.I)

# CSS colour names that show up in laser artwork. Anything else unnamed is
# treated as black, which is also what a renderer does with an unknown paint.
NAMED_COLORS = {
    "black": "#000000", "white": "#ffffff", "red": "#ff0000", "blue": "#0000ff",
    "green": "#008000", "lime": "#00ff00", "yellow": "#ffff00", "orange": "#ffa500",
    "cyan": "#00ffff", "aqua": "#00ffff", "magenta": "#ff00ff", "fuchsia": "#ff00ff",
    "purple": "#800080", "gray": "#808080", "grey": "#808080", "silver": "#c0c0c0",
    "maroon": "#800000", "navy": "#000080", "teal": "#008080", "olive": "#808000",
    "brown": "#a52a2a", "pink": "#ffc0cb",
}  # fmt: skip

SKIPPED_TAGS = {"text": "Text", "image": "Image", "foreignObject": "Image"}
NON_RENDERING = {
    "defs", "title", "desc", "metadata", "style", "clipPath", "mask", "pattern",
    "marker", "symbol", "linearGradient", "radialGradient", "filter", "script",
    "namedview",
}  # fmt: skip
INHERITED = ("fill", "stroke", "display", "visibility")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _length_mm(value: str | None) -> float | None:
    """A width/height as millimetres, or None when absent or a percentage."""
    match = _LENGTH.match(value or "")
    if not match or match.group(2) == "%":
        return None
    unit = match.group(2).lower()
    if unit not in MM_PER:
        return None
    return float(match.group(1)) * MM_PER[unit]


def _user_length(value: str | None, default: float = 0.0) -> float:
    match = _LENGTH.match(value or "")
    return float(match.group(1)) if match else default


# --------------------------------------------------------------------------
# Colour
# --------------------------------------------------------------------------


def normalise_color(value: str) -> str | None:
    """``#RRGGBB`` for any CSS colour we understand; None for ``none``/unusable."""
    v = value.strip().lower()
    if not v or v in ("none", "transparent"):
        return None
    if v.startswith("#"):
        h = v[1:]
        if len(h) in (3, 4):
            h = "".join(ch * 2 for ch in h[:3])
        if len(h) in (6, 8) and re.fullmatch(r"[0-9a-f]+", h):
            return "#" + h[:6].upper()
        return "#000000"
    m = _RGB.fullmatch(v)
    if m:
        parts = [p.strip() for p in re.split(r"[,\s/]+", m.group(1)) if p.strip()]
        rgb = []
        for p in parts[:3]:
            n = float(p[:-1]) * 2.55 if p.endswith("%") else float(p)
            rgb.append(max(0, min(255, round(n))))
        if len(rgb) == 3:
            return "#{:02X}{:02X}{:02X}".format(*rgb)
    if v in NAMED_COLORS:
        return NAMED_COLORS[v].upper()
    if v.startswith("url("):
        return "#000000"  # gradient/pattern: no flat colour to read, keep the shape
    return "#000000"


def _rgb(hex_color: str) -> tuple[int, int, int]:
    return (int(hex_color[1:3], 16), int(hex_color[3:5], 16), int(hex_color[5:7], 16))


def _nearest_palette_index(hex_color: str, allowed: list[int]) -> int:
    r, g, b = _rgb(hex_color)

    def dist(i: int) -> int:
        pr, pg, pb = _rgb(LIGHTBURN_COLORS[i])
        return (r - pr) ** 2 + (g - pg) ** 2 + (b - pb) ** 2

    return min(allowed, key=dist)


# --------------------------------------------------------------------------
# Transforms
# --------------------------------------------------------------------------


def parse_transform(text: str | None) -> Matrix:
    """An SVG ``transform`` list as one matrix (the list applies right to left)."""
    result = IDENTITY
    for name, args in _TRANSFORM.findall(text or ""):
        n = [float(x) for x in _NUMBER.findall(args)]
        if name == "matrix" and len(n) == 6:
            m: Matrix = (n[0], n[1], n[2], n[3], n[4], n[5])
        elif name == "translate" and n:
            m = (1.0, 0.0, 0.0, 1.0, n[0], n[1] if len(n) > 1 else 0.0)
        elif name == "scale" and n:
            m = (n[0], 0.0, 0.0, n[1] if len(n) > 1 else n[0], 0.0, 0.0)
        elif name == "rotate" and n:
            a = math.radians(n[0])
            c, s = math.cos(a), math.sin(a)
            m = (c, s, -s, c, 0.0, 0.0)
            if len(n) >= 3:
                cx, cy = n[1], n[2]
                m = mat_mul(mat_mul((1, 0, 0, 1, cx, cy), m), (1, 0, 0, 1, -cx, -cy))
        elif name == "skewX" and n:
            m = (1.0, 0.0, math.tan(math.radians(n[0])), 1.0, 0.0, 0.0)
        elif name == "skewY" and n:
            m = (1.0, math.tan(math.radians(n[0])), 0.0, 1.0, 0.0, 0.0)
        else:
            continue
        result = mat_mul(result, m)
    return result


# --------------------------------------------------------------------------
# Primitive shapes -> contours (SVG user units, Y down)
# --------------------------------------------------------------------------


def _ellipse(cx: float, cy: float, rx: float, ry: float) -> Contour:
    kx, ky = rx * KAPPA, ry * KAPPA
    c = Contour(start=(cx + rx, cy), closed=True)
    c.segments += [
        Segment("C", (cx, cy + ry), c1=(cx + rx, cy + ky), c2=(cx + kx, cy + ry)),
        Segment("C", (cx - rx, cy), c1=(cx - kx, cy + ry), c2=(cx - rx, cy + ky)),
        Segment("C", (cx, cy - ry), c1=(cx - rx, cy - ky), c2=(cx - kx, cy - ry)),
        Segment("C", (cx + rx, cy), c1=(cx + kx, cy - ry), c2=(cx + rx, cy - ky)),
    ]
    return c


def _rect(x: float, y: float, w: float, h: float, rx: float, ry: float) -> Contour:
    rx, ry = min(rx, w / 2), min(ry, h / 2)
    if rx <= 1e-9 or ry <= 1e-9:
        c = Contour(start=(x, y), closed=True)
        c.segments += [
            Segment("L", (x + w, y)),
            Segment("L", (x + w, y + h)),
            Segment("L", (x, y + h)),
            Segment("L", (x, y)),
        ]
        return c
    kx, ky = rx * KAPPA, ry * KAPPA
    c = Contour(start=(x + rx, y), closed=True)
    c.segments += [
        Segment("L", (x + w - rx, y)),
        Segment("C", (x + w, y + ry), c1=(x + w - rx + kx, y), c2=(x + w, y + ry - ky)),
        Segment("L", (x + w, y + h - ry)),
        Segment("C", (x + w - rx, y + h), c1=(x + w, y + h - ry + ky), c2=(x + w - rx + kx, y + h)),
        Segment("L", (x + rx, y + h)),
        Segment("C", (x, y + h - ry), c1=(x + rx - kx, y + h), c2=(x, y + h - ry + ky)),
        Segment("L", (x, y + ry)),
        Segment("C", (x + rx, y), c1=(x, y + ry - ky), c2=(x + rx - kx, y)),
    ]
    return c


def _poly(points_attr: str, closed: bool) -> list[Contour]:
    nums = [float(n) for n in _NUMBER.findall(points_attr or "")]
    pts = list(zip(nums[0::2], nums[1::2], strict=False))
    if len(pts) < 2:
        return []
    c = Contour(start=pts[0], closed=closed)
    c.segments = [Segment("L", p) for p in pts[1:]]
    if closed:
        c.segments.append(Segment("L", pts[0]))
    return [c]


def _element_contours(elem: ET.Element, tag: str) -> list[Contour]:
    a = elem.get
    if tag == "path":
        return parse_path_data(a("d") or "")
    if tag == "rect":
        w, h = _user_length(a("width")), _user_length(a("height"))
        if w <= 0 or h <= 0:
            return []
        rx_raw, ry_raw = a("rx"), a("ry")
        rx = _user_length(rx_raw if rx_raw is not None else ry_raw)
        ry = _user_length(ry_raw if ry_raw is not None else rx_raw)
        return [_rect(_user_length(a("x")), _user_length(a("y")), w, h, rx, ry)]
    if tag == "circle":
        r = _user_length(a("r"))
        return [_ellipse(_user_length(a("cx")), _user_length(a("cy")), r, r)] if r > 0 else []
    if tag == "ellipse":
        rx, ry = _user_length(a("rx")), _user_length(a("ry"))
        if rx <= 0 or ry <= 0:
            return []
        return [_ellipse(_user_length(a("cx")), _user_length(a("cy")), rx, ry)]
    if tag == "line":
        c = Contour(start=(_user_length(a("x1")), _user_length(a("y1"))))
        c.segments = [Segment("L", (_user_length(a("x2")), _user_length(a("y2"))))]
        return [c]
    if tag in ("polyline", "polygon"):
        return _poly(a("points") or "", closed=tag == "polygon")
    return []


# --------------------------------------------------------------------------
# Styles
# --------------------------------------------------------------------------


def _declarations(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in text.split(";"):
        if ":" in part:
            k, v = part.split(":", 1)
            out[k.strip().lower()] = v.strip()
    return out


def _stylesheet(root: ET.Element) -> dict[str, dict[str, str]]:
    """Simple ``tag`` / ``.class`` / ``#id`` rules from every ``<style>`` block."""
    rules: dict[str, dict[str, str]] = {}
    for node in root.iter():
        if _local(node.tag) != "style" or not node.text:
            continue
        css = re.sub(r"/\*.*?\*/", "", node.text, flags=re.S)
        for selectors, body in re.findall(r"([^{}]+)\{([^}]*)\}", css):
            decls = _declarations(body)
            for sel in selectors.split(","):
                sel = sel.strip()
                if re.fullmatch(r"[.#]?[\w-]+", sel):
                    rules.setdefault(sel, {}).update(decls)
    return rules


def _own_style(elem: ET.Element, tag: str, rules: dict[str, dict[str, str]]) -> dict[str, str]:
    """Declared properties on this element: sheet rules, then attributes, then ``style``."""
    props: dict[str, str] = {}
    props.update(rules.get(tag, {}))
    for cls in (elem.get("class") or "").split():
        props.update(rules.get("." + cls, {}))
    if elem.get("id"):
        props.update(rules.get("#" + elem.get("id", ""), {}))
    # Presentation attributes lose to the stylesheet in CSS, but real files that
    # carry both agree, and inline style (applied last) is what wins in practice.
    for prop in (*INHERITED, "fill-opacity", "stroke-opacity", "opacity"):
        if elem.get(prop) is not None and prop not in props:
            props[prop] = elem.get(prop, "")
    props.update(_declarations(elem.get("style") or ""))
    return props


# --------------------------------------------------------------------------
# Document
# --------------------------------------------------------------------------


def _root_matrix(root: ET.Element) -> Matrix:
    """User units -> Y-up millimetres, origin at the canvas's bottom-left."""
    vb = [float(n) for n in _NUMBER.findall(root.get("viewBox") or "")]
    w_mm, h_mm = _length_mm(root.get("width")), _length_mm(root.get("height"))
    if len(vb) == 4 and vb[2] > 0 and vb[3] > 0:
        vx, vy, vw, vh = vb
        sx = w_mm / vw if w_mm else None
        sy = h_mm / vh if h_mm else None
        if sx is None and sy is None:
            sx = sy = MM_PER["px"]
        elif sx is None:
            sx = sy
        elif sy is None:
            sy = sx
        scale = min(sx, sy)  # preserveAspectRatio's default is "meet"
        return (scale, 0.0, 0.0, -scale, -scale * vx, scale * (vh + vy))
    scale = MM_PER["px"]
    height = h_mm / scale if h_mm else 0.0
    return (scale, 0.0, 0.0, -scale, 0.0, scale * height)


def parse_svg(path: Path) -> Project:
    """Parse an ``.svg`` file into a :class:`Project` (Y-up millimetres)."""
    return parse_svg_text(Path(path).read_bytes(), source=str(path))


def parse_svg_text(data: bytes | str, *, source: str = "") -> Project:
    root = ET.fromstring(data)
    if _local(root.tag) != "svg":
        raise ValueError("not an SVG document (root element is not <svg>)")

    rules = _stylesheet(root)
    by_id = {e.get("id"): e for e in root.iter() if e.get("id")}
    project = Project(source=source)
    shapes: list[tuple[str, bool, list[Contour]]] = []  # (colour, stroked, contours)

    def skip(name: str) -> None:
        project.skipped[name] = project.skipped.get(name, 0) + 1

    def walk(elem: ET.Element, matrix: Matrix, inherited: dict[str, str], depth: int) -> None:
        tag = _local(elem.tag)
        if tag in NON_RENDERING or depth > 40:
            return
        if tag in SKIPPED_TAGS:
            skip(SKIPPED_TAGS[tag])
            return

        props = dict(inherited)
        own = _own_style(elem, tag, rules)
        props.update(own)
        declared = _declarations(elem.get("style") or "")
        if any(elem.get(k) or declared.get(k) for k in ("clip-path", "mask")):
            skip("clip paths/masks (drawn unclipped)")
        if props.get("display", "").lower() == "none" or props.get(
            "visibility", ""
        ).lower() in ("hidden", "collapse"):
            return
        if tag == "svg" or tag == "g" or tag == "a" or tag == "switch":
            m = mat_mul(matrix, parse_transform(elem.get("transform")))
            for child in elem:
                walk(child, m, _inherit(props), depth + 1)
            return
        m = mat_mul(matrix, parse_transform(elem.get("transform")))
        if tag == "use":
            ref = (elem.get("{http://www.w3.org/1999/xlink}href") or elem.get("href") or "")[1:]
            target = by_id.get(ref)
            if target is not None:
                dx, dy = _user_length(elem.get("x")), _user_length(elem.get("y"))
                walk(target, mat_mul(m, (1, 0, 0, 1, dx, dy)), _inherit(props), depth + 1)
            return

        contours = _element_contours(elem, tag)
        if not contours:
            return
        stroke = normalise_color(props["stroke"]) if "stroke" in props else None
        fill_raw = props.get("fill", "#000000")  # SVG's default paint is black
        fill = normalise_color(fill_raw)
        opaque = _opacity(props, "opacity") > 0
        if not opaque:
            skip("invisible shapes")
            return
        if stroke and _opacity(props, "stroke-opacity") > 0:
            colour, stroked = stroke, True
        elif fill and _opacity(props, "fill-opacity") > 0 and tag not in ("line", "polyline"):
            colour, stroked = fill, False
        else:
            skip("invisible shapes")
            return
        mapped = [c.mapped(lambda p, m=m: _apply(m, p)) for c in contours]
        shapes.append((colour, stroked, mapped))

    walk(root, _root_matrix(root), {}, 0)
    _assign_layers(project, shapes)
    return project


def _inherit(props: dict[str, str]) -> dict[str, str]:
    return {k: v for k, v in props.items() if k in INHERITED}


def _opacity(props: dict[str, str], key: str) -> float:
    try:
        return float(props.get(key, "1"))
    except ValueError:
        return 1.0


def _apply(m: Matrix, p: tuple[float, float]) -> tuple[float, float]:
    a, b, c, d, e, f = m
    return (a * p[0] + c * p[1] + e, b * p[0] + d * p[1] + f)


def _assign_layers(project: Project, shapes: list[tuple[str, bool, list[Contour]]]) -> None:
    """Give each distinct colour a layer, preferring its own LightBurn palette index."""
    palette_index = {c.upper(): i for i, c in enumerate(LIGHTBURN_COLORS)}
    stroked_colours = {c for c, stroked, _ in shapes if stroked}
    order: list[str] = []
    for colour, _, _ in shapes:
        if colour not in order:
            order.append(colour)

    index_of: dict[str, int] = {}
    taken: set[int] = set()
    for colour in order:  # exact palette colours first, so they keep C00-C29
        if colour in palette_index:
            index_of[colour] = palette_index[colour]
            taken.add(palette_index[colour])
    free = [i for i in range(len(LIGHTBURN_COLORS)) if i not in taken]
    merged = 0
    for colour in order:
        if colour in index_of:
            continue
        if free:
            index_of[colour] = free.pop(0)
            taken.add(index_of[colour])
        else:  # more than 30 colours: fold the rest onto the nearest used layer
            index_of[colour] = _nearest_palette_index(colour, sorted(taken))
            merged += 1
    if merged:
        project.skipped["colours merged into nearest layer"] = merged

    for colour in order:
        idx = index_of[colour]
        if idx in project.layers:
            continue
        is_palette = colour in palette_index
        project.layers[idx] = Layer(
            index=idx,
            name=f"C{idx:02d}" if is_palette else colour,
            kind="Cut" if colour in stroked_colours else "Scan",
            color=colour,
        )
    for colour, _, contours in shapes:
        project.shapes.append(Shape(cut_index=index_of[colour], kind="Path", contours=contours))
