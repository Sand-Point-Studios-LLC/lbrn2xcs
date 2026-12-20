"""Command-line entry point for lbrn2xcs.

    lbrn2xcs INPUT [--out DIR] [--format svg|dxf|xcs|lbrn2|both|all] [--recursive]

INPUT is a ``.lbrn``/``.lbrn2``/``.svg`` file or a folder of them. Output mirrors the input
folder structure under ``--out`` when recursing, so a nested library converts in
one pass without collapsing everything into a single directory.
"""

from __future__ import annotations

import argparse
import sys
import traceback
from pathlib import Path

from .lbrn import parse_lbrn
from .model import Project
from .settings_map import SOURCE_MACHINES, Machine, convert
from .svg_out import project_to_svg

SUFFIXES = (".lbrn", ".lbrn2", ".svg")


def _find_inputs(root: Path, recursive: bool) -> list[Path]:
    if root.is_file():
        return [root]
    pattern = "**/*" if recursive else "*"
    return sorted(p for p in root.glob(pattern) if p.suffix.lower() in SUFFIXES)


def _output_path(source: Path, input_root: Path, out_dir: Path | None, suffix: str) -> Path:
    """Where *source* should be written, mirroring its path under *input_root*.

    Purely a path computation — it never touches the filesystem, so a single-file
    input (where *source* and *input_root* are the same path) lands flat in
    *out_dir* rather than trying to relativise a path against itself.
    """
    if out_dir is None:
        return source.with_suffix(suffix)
    relative = Path(source.name)
    if source != input_root:
        try:
            candidate = source.relative_to(input_root)
        except ValueError:
            candidate = Path(source.name)
        if candidate.name:
            relative = candidate
    return out_dir / relative.with_suffix(suffix)


def _summarise(project: Project) -> str:
    min_x, min_y, max_x, max_y = project.bbox()
    layers = ",".join(f"C{layer.index:02d}" for layer in project.used_layers())
    parts = [
        f"{len(project.shapes)} shapes",
        f"{max_x - min_x:.1f}x{max_y - min_y:.1f}mm",
        f"layers [{layers}]" if layers else "no layers",
    ]
    if project.skipped:
        parts.append(
            "skipped " + ", ".join(f"{k}x{v}" for k, v in sorted(project.skipped.items()))
        )
    return "  ".join(parts)


def _settings_report(project: Project, machine: Machine) -> list[str]:
    """One line per used layer showing the LightBurn -> P3 translation."""
    lines = []
    for layer in project.used_layers():
        s = convert(layer, source=machine)
        op = {"VECTOR_CUTTING": "cut", "VECTOR_ENGRAVING": "line", "FILL_VECTOR_ENGRAVING": "fill"}[
            s.operation
        ]
        flags = []
        if s.ignored:
            flags.append("output off in LightBurn")
        if layer.hidden:
            flags.append("hidden")
        if s.note:
            flags.append(s.note)
        if s.density is not None:
            flags.append(f"density {s.density:g}")
        lines.append(
            f"      C{layer.index:02d} {layer.display_name[:24]:26} "
            f"{layer.speed or 0:7.1f}mm/s {layer.max_power or 0:3.0f}% x{layer.num_passes}"
            f"  ->  {op:4} {s.speed:7.1f}mm/s {s.power:5.1f}% x{s.repeat}"
            + ("  [" + "; ".join(flags) + "]" if flags else "")
        )
    return lines


def parse_input(source: Path) -> Project:
    """Read *source* by its extension: LightBurn project or SVG artwork."""
    if source.suffix.lower() == ".svg":
        from .svg_in import parse_svg

        return parse_svg(source)
    return parse_lbrn(source)


def convert_one(
    source: Path,
    input_root: Path,
    out_dir: Path | None,
    formats: tuple[str, ...],
    tolerance: float,
    machine: Machine | None = None,
    power_scale: float = 1.0,
) -> tuple[Project, list[Path]]:
    project = parse_input(source)
    written: list[Path] = []

    def target_for(suffix: str) -> Path | None:
        """The output path, or None when it would overwrite the input itself."""
        target = _output_path(source, input_root, out_dir, suffix)
        if target.resolve() == source.resolve():
            return None
        target.parent.mkdir(parents=True, exist_ok=True)
        return target

    if "svg" in formats and (target := target_for(".svg")):
        target.write_text(project_to_svg(project, title=source.stem), encoding="utf-8")
        written.append(target)

    if "dxf" in formats and (target := target_for(".dxf")):
        from .dxf_out import write_dxf  # lazy: only needed when DXF is requested

        write_dxf(project, target, tolerance=tolerance)
        written.append(target)

    if "lbrn2" in formats and (target := target_for(".lbrn2")):
        from .lbrn_out import write_lbrn2

        write_lbrn2(project, target, title=source.name)
        written.append(target)

    if "xcs" in formats and (target := target_for(".xcs")):
        from .xcs_out import write_xcs

        write_xcs(
            project,
            target,
            title=source.stem,
            source_machine=machine,
            power_scale=power_scale,
        )
        written.append(target)

    return project, written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="lbrn2xcs",
        description="Convert LightBurn projects and SVG artwork to XCS, LightBurn, SVG and DXF.",
    )
    parser.add_argument("input", type=Path, help="A .lbrn/.lbrn2/.svg file or a folder of them")
    parser.add_argument(
        "--out", type=Path, default=None, help="Output directory (default: alongside each input)"
    )
    parser.add_argument(
        "--format",
        choices=("svg", "dxf", "xcs", "lbrn2", "both", "all"),
        default="svg",
        help=(
            "Output format(s). 'both' = svg+dxf; 'lbrn2' writes a LightBurn project. "
            "'xcs' writes native XCS project "
            "files and is EXPERIMENTAL — verify one opens in your XCS build before "
            "trusting a batch (see docs/plan.md)."
        ),
    )
    parser.add_argument("--recursive", action="store_true", help="Recurse into subfolders")
    parser.add_argument(
        "--tolerance",
        type=float,
        default=0.05,
        help="DXF bezier flattening tolerance in mm (default: 0.05)",
    )
    parser.add_argument(
        "--source-machine",
        choices=(*SOURCE_MACHINES, "none"),
        default="none",
        help=(
            "Machine the LightBurn settings were tuned on, used to translate "
            "power/speed for the xTool P3 when writing .xcs. The default, 'none', "
            "keeps XCS's own defaults so you set power for your own machine"
        ),
    )
    parser.add_argument(
        "--power-scale",
        type=float,
        default=1.0,
        help=(
            "Multiply translated energy. Below 1.0 runs deliberately light while "
            "calibrating, e.g. 0.8 (default: 1.0)"
        ),
    )
    parser.add_argument("--quiet", action="store_true", help="Only report failures")
    args = parser.parse_args(argv)

    if not args.input.exists():
        parser.error(f"input not found: {args.input}")

    formats: tuple[str, ...] = {
        "both": ("svg", "dxf"),
        "all": ("svg", "dxf", "xcs", "lbrn2"),
    }.get(args.format, (args.format,))

    machine = SOURCE_MACHINES.get(args.source_machine)
    if "xcs" in formats and not args.quiet:
        if machine:
            print(f"Translating settings: {machine.name} -> xTool P3 80W", end="")
            print(f" (energy x{args.power_scale:g})" if args.power_scale != 1.0 else "")
        else:
            print("Settings: leaving XCS defaults (no translation)")

    inputs = _find_inputs(args.input, args.recursive)
    if not inputs:
        print("No .lbrn/.lbrn2/.svg files found.", file=sys.stderr)
        return 1

    if not args.quiet:
        print(f"Converting {len(inputs)} file(s) to {'/'.join(formats)}")

    failures: list[tuple[Path, str]] = []
    empty: list[Path] = []
    for source in inputs:
        try:
            project, written = convert_one(
                source,
                args.input,
                args.out,
                formats,
                args.tolerance,
                machine=machine,
                power_scale=args.power_scale,
            )
        except Exception as exc:  # noqa: BLE001 — one bad file must not stop a batch
            failures.append((source, f"{type(exc).__name__}: {exc}"))
            print(f"  FAIL {source.name}: {type(exc).__name__}: {exc}", file=sys.stderr)
            if not args.quiet:
                traceback.print_exc(limit=3, file=sys.stderr)
            continue

        if not project.shapes:
            empty.append(source)
        if not args.quiet:
            names = ", ".join(p.name for p in written)
            print(f"  {source.name} -> {names}")
            print(f"      {_summarise(project)}")
            if "xcs" in formats and machine is not None:
                for line in _settings_report(project, machine):
                    print(line)
                used = project.used_layers()
                if used and all(not layer.output for layer in used):
                    print(
                        "      NOTE: every layer has output off in LightBurn, so "
                        "nothing will process until you enable one in XCS"
                    )

    ok = len(inputs) - len(failures)
    print(f"\nDone: {ok}/{len(inputs)} converted.")
    if empty:
        print(f"{len(empty)} file(s) produced no geometry:")
        for source in empty[:10]:
            print(f"  - {source}")
        if len(empty) > 10:
            print(f"  ... and {len(empty) - 10} more")
    if failures:
        print(f"{len(failures)} failure(s):", file=sys.stderr)
        for source, message in failures:
            print(f"  - {source}: {message}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
