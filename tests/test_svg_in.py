"""SVG input and .lbrn2 output."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from lbrn2xcs.cli import main
from lbrn2xcs.lbrn import parse_lbrn
from lbrn2xcs.lbrn_out import project_to_lbrn2
from lbrn2xcs.model import Contour, Layer, Project, Segment, Shape
from lbrn2xcs.svg_in import normalise_color, parse_svg_text, parse_transform


def svg(body: str, attrs: str = 'width="100mm" height="50mm" viewBox="0 0 100 50"') -> str:
    return f'<svg xmlns="http://www.w3.org/2000/svg" {attrs}>{body}</svg>'


def bbox(project: Project) -> tuple[float, float, float, float]:
    return tuple(round(v, 3) for v in project.bbox())  # type: ignore[return-value]


def test_units_and_y_flip():
    p = parse_svg_text(
        svg('<rect x="10" y="5" width="20" height="10" stroke="#ff0000" fill="none"/>')
    )
    # SVG y runs down from the top of a 50 mm canvas; ours runs up from the bottom.
    assert bbox(p) == (10.0, 35.0, 30.0, 45.0)


def test_scale_from_mm_width_over_viewbox():
    p = parse_svg_text(
        svg(
            '<rect width="50" height="25" stroke="#000" fill="none"/>',
            'width="100mm" height="50mm" viewBox="0 0 50 25"',
        )
    )
    assert bbox(p) == (0.0, 0.0, 100.0, 50.0)


def test_unitless_means_css_pixels():
    p = parse_svg_text(
        svg('<rect width="96" height="96" stroke="#000" fill="none"/>', 'width="96" height="96"')
    )
    assert bbox(p) == (0.0, 0.0, 25.4, 25.4)


def test_inches_and_viewbox_origin_offset():
    p = parse_svg_text(
        svg(
            '<rect x="10" y="10" width="10" height="10" stroke="#000" fill="none"/>',
            'width="1in" height="1in" viewBox="10 10 10 10"',
        )
    )
    assert bbox(p) == (0.0, 0.0, 25.4, 25.4)


def test_palette_colour_keeps_its_layer_index():
    p = parse_svg_text(
        svg(
            '<path d="M0 0 L10 0" stroke="#0000FF" fill="none"/>'
            '<path d="M0 5 L10 5" stroke="#ff0000" fill="none"/>'
        )
    )
    assert sorted(p.layers) == [1, 2]
    assert p.layers[1].color == "#0000FF"
    assert p.layers[1].name == "C01"


def test_unknown_colours_take_free_layers():
    p = parse_svg_text(
        svg(
            '<path d="M0 0 L10 0" stroke="#123456" fill="none"/>'
            '<path d="M0 5 L10 5" stroke="#000000" fill="none"/>'
        )
    )
    assert p.layers[0].color == "#000000"  # black keeps C00
    other = next(layer for layer in p.layers.values() if layer.color == "#123456")
    assert other.index != 0
    assert other.name == "#123456"


def test_fill_only_shapes_become_scan_layers():
    p = parse_svg_text(svg('<rect width="10" height="10" fill="#ff0000"/>'))
    assert p.layers[2].kind == "Scan"


def test_stroke_wins_over_fill_and_layer_is_cut():
    p = parse_svg_text(svg('<rect width="10" height="10" fill="#00ff00" stroke="#ff0000"/>'))
    assert list(p.layers) == [2]
    assert p.layers[2].kind == "Cut"


def test_none_paint_is_skipped_and_counted():
    p = parse_svg_text(svg('<rect width="10" height="10" fill="none" stroke="none"/>'))
    assert not p.shapes
    assert p.skipped == {"invisible shapes": 1}


def test_text_and_images_are_reported_not_converted():
    p = parse_svg_text(svg('<text>hi</text><image href="x.png"/><rect width="5" height="5"/>'))
    assert p.skipped == {"Text": 1, "Image": 1}
    assert len(p.shapes) == 1


def test_illustrator_style_classes_and_inheritance():
    p = parse_svg_text(
        svg(
            "<style>.st0{fill:none;stroke:#0000FF;stroke-width:1}</style>"
            '<g><rect class="st0" width="10" height="10"/></g>'
        )
    )
    assert list(p.layers) == [1]
    assert p.layers[1].kind == "Cut"


def test_group_transform_and_stroke_inherited():
    p = parse_svg_text(
        svg(
            '<g stroke="#ff0000" fill="none" transform="translate(10 0)">'
            '<path d="M0 0 L10 0"/></g>'
        )
    )
    assert list(p.layers) == [2]
    assert bbox(p)[0] == 10.0 and bbox(p)[2] == 20.0


def test_hidden_shapes_are_dropped():
    p = parse_svg_text(
        svg(
            '<rect width="5" height="5" display="none"/>'
            '<rect width="5" height="5" visibility="hidden"/>'
        )
    )
    assert not p.shapes


def test_clip_paths_are_reported_not_applied():
    p = parse_svg_text(
        svg(
            '<defs><clipPath id="c"><rect width="1" height="1"/></clipPath></defs>'
            '<g clip-path="url(#c)"><rect width="10" height="10" stroke="#000" fill="none"/></g>'
        )
    )
    assert bbox(p) == (0.0, 40.0, 10.0, 50.0)
    assert p.skipped == {"clip paths/masks (drawn unclipped)": 1}


def test_use_references_with_offset():
    p = parse_svg_text(
        svg(
            '<defs><rect id="r" width="5" height="5" fill="none" stroke="#000"/></defs>'
            '<use href="#r" x="20" y="0"/>'
        )
    )
    assert bbox(p)[0] == 20.0


def test_circle_is_closed_and_round():
    p = parse_svg_text(svg('<circle cx="50" cy="25" r="10" stroke="#000" fill="none"/>'))
    contour = p.shapes[0].contours[0]
    assert contour.closed and len(contour.segments) == 4
    x0, y0, x1, y1 = bbox(p)
    assert (x1 - x0, y1 - y0) == pytest.approx((20.0, 20.0), abs=0.01)


def test_rounded_rect_extent():
    p = parse_svg_text(svg('<rect width="40" height="20" rx="5" stroke="#000" fill="none"/>'))
    assert bbox(p) == (0.0, 30.0, 40.0, 50.0)


def test_polygon_closes_and_polyline_does_not():
    p = parse_svg_text(
        svg(
            '<polygon points="0,0 10,0 10,10" stroke="#000" fill="none"/>'
            '<polyline points="0,20 10,20 10,30" stroke="#000" fill="none"/>'
        )
    )
    closed = [c.closed for s in p.shapes for c in s.contours]
    assert closed == [True, False]


def test_not_an_svg_raises():
    with pytest.raises(ValueError):
        parse_svg_text("<html/>")


def test_transform_composition():
    m = parse_transform("translate(10 0) scale(2)")
    assert m == (2.0, 0.0, 0.0, 2.0, 10.0, 0.0)
    r = parse_transform("rotate(90)")
    assert r[0] == pytest.approx(0.0, abs=1e-12) and r[1] == pytest.approx(1.0)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("#f00", "#FF0000"),
        ("rgb(0, 0, 255)", "#0000FF"),
        ("rgb(100%, 0%, 0%)", "#FF0000"),
        ("red", "#FF0000"),
        ("none", None),
        ("transparent", None),
    ],
)
def test_colour_parsing(raw, expected):
    assert normalise_color(raw) == expected


# --------------------------------------------------------------------------
# .lbrn2 writer
# --------------------------------------------------------------------------


def sample_project() -> Project:
    square = Contour(start=(0, 0), closed=True)
    square.segments = [
        Segment("L", (10, 0)),
        Segment("L", (10, 10)),
        Segment("L", (0, 10)),
        Segment("L", (0, 0)),
    ]
    curve = Contour(start=(20, 0))
    curve.segments = [Segment("C", (30, 10), c1=(22, 8), c2=(28, 12))]
    circle = Contour(start=(5, 0), closed=True)
    k = 5 * 4 / 3 * (math.sqrt(2) - 1)
    circle.segments = [
        Segment("C", (0, 5), c1=(5, k), c2=(k, 5)),
        Segment("C", (5, 0), c1=(-k, 5), c2=(0, k)),
    ]
    project = Project(source="x")
    project.layers[2] = Layer(index=2, name="Cut me", kind="Cut")
    project.layers[5] = Layer(index=5, name="Fill", kind="Scan")
    project.shapes = [
        Shape(2, "Path", [square, curve]),
        Shape(5, "Path", [circle]),
    ]
    return project


def test_lbrn2_round_trips_through_the_parser(tmp_path: Path):
    original = sample_project()
    path = tmp_path / "out.lbrn2"
    path.write_text(project_to_lbrn2(original), encoding="utf-8")
    back = parse_lbrn(path)

    assert sorted(back.layers) == [2, 5]
    assert back.layers[5].kind == "Scan"
    assert back.layers[2].name == "Cut me"
    assert [s.cut_index for s in back.shapes] == [2, 5]
    assert [len(s.contours) for s in back.shapes] == [2, 1]
    assert [c.closed for c in back.shapes[0].contours] == [True, False]

    curve = back.shapes[0].contours[1].segments[0]
    assert curve.kind == "C"
    assert curve.c1 == (22, 8) and curve.c2 == (28, 12)
    assert back.bbox() == pytest.approx(original.bbox(), abs=1e-3)


def test_lbrn2_uses_low_placeholder_power_when_unset():
    text = project_to_lbrn2(sample_project())
    assert '<maxPower Value="10"/>' in text and '<speed Value="100"/>' in text


def test_lbrn2_keeps_real_power_and_escapes_names():
    p = sample_project()
    p.layers[2].max_power, p.layers[2].speed, p.layers[2].name = 55.0, 12.0, 'A & "B"'
    text = project_to_lbrn2(p)
    assert '<maxPower Value="55"/>' in text
    assert "A &amp; &quot;B&quot;" in text


def test_svg_to_lbrn2_to_parser_end_to_end(tmp_path: Path):
    src = tmp_path / "art.svg"
    src.write_text(
        svg('<rect x="10" y="10" width="30" height="20" stroke="#0000ff" fill="none"/>'),
        encoding="utf-8",
    )
    assert main([str(src), "--format", "lbrn2", "--quiet"]) == 0
    back = parse_lbrn(tmp_path / "art.lbrn2")
    assert back.shapes[0].cut_index == 1
    assert bbox(back) == (10.0, 20.0, 40.0, 40.0)


def test_svg_to_all_formats(tmp_path: Path):
    src = tmp_path / "art.svg"
    src.write_text(
        svg('<circle cx="20" cy="20" r="10" stroke="#ff0000" fill="none"/>'), encoding="utf-8"
    )
    assert main([str(src), "--format", "all", "--out", str(tmp_path / "o"), "--quiet"]) == 0
    assert {p.suffix for p in (tmp_path / "o").iterdir()} == {".svg", ".dxf", ".xcs", ".lbrn2"}


def test_svg_in_svg_out_does_not_overwrite_input(tmp_path: Path):
    src = tmp_path / "art.svg"
    body = svg('<rect width="10" height="10" stroke="#000" fill="none"/>')
    src.write_text(body, encoding="utf-8")
    assert main([str(src), "--format", "svg", "--quiet"]) == 0
    assert src.read_text(encoding="utf-8") == body
