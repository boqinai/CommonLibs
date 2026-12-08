"""Generate the Web palette from the Dart compile-time color values."""

import argparse
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def render() -> str:
    manifest = (ROOT / "pubspec.yaml").read_text(encoding="utf-8")
    version = re.search(r"^version: (\S+)$", manifest, re.M)
    if version is None:
        raise ValueError("Missing package version")
    source = (ROOT / "lib/src/color_values.dart").read_text(encoding="utf-8")
    entries = re.findall(r"static const (light|dark)(\w+) = Color\(0x([0-9A-Fa-f]{8})\);", source)
    palettes: dict[str, dict[str, str]] = {"light": {}, "dark": {}}
    if len(entries) != source.count("static const "):
        raise ValueError("Unsupported color declaration")
    for mode, name, argb in entries:
        role = re.sub(r"(?<!^)(?=[A-Z])", "-", name).lower()
        alpha = int(argb[:2], 16)
        rgb = argb[2:].upper()
        if role in palettes[mode]:
            raise ValueError(f"Duplicate role: {mode}.{role}")
        if alpha == 255:
            palettes[mode][role] = f"#{rgb}"
        else:
            channels = [int(rgb[i:i + 2], 16) for i in (0, 2, 4)]
            red, green, blue = channels
            palettes[mode][role] = f"rgba({red}, {green}, {blue}, {alpha / 255:.3g})"
    if not palettes["light"] or palettes["light"].keys() != palettes["dark"].keys():
        raise ValueError("Light and dark palettes must contain the same roles")
    blocks = [f"/* common_design {version[1]} — generated semantic color contract. */"]
    for mode, selector in (("light", ":root"), ("dark", "[data-common-theme='dark']")):
        declarations = "\n".join(
            f"  --common-{role}: {value};" for role, value in palettes[mode].items()
        )
        if mode == "dark":
            blocks.append("")
        blocks.append(f"{selector} {{\n{declarations}\n}}")
    return "\n".join(blocks) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    output = ROOT / "web/common-colors.css"
    css = render()
    if args.check:
        if output.read_text(encoding="utf-8") != css:
            raise SystemExit("Web palette is stale. Run python common_design/tool/generate_css.py.")
    else:
        output.write_text(css, encoding="utf-8", newline="\n")
