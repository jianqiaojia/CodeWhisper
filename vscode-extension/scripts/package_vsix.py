#!/usr/bin/env python3
"""Zero-dependency offline .vsix packager for the CodeWhisper VS Code companion extension."""

from __future__ import annotations

import argparse
import json
import sys
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

EXTENSION_ROOT = Path(__file__).resolve().parent.parent

PACKAGED_FILES: tuple[str, ...] = (
    "package.json",
    "extension.js",
    "lib/tab_state.js",
    "lib/hub_client.js",
    "README.md",
)

CONTENT_TYPES_XML = """<?xml version="1.0" encoding="utf-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension=".json" ContentType="application/json"/>
  <Default Extension=".js" ContentType="application/javascript"/>
  <Default Extension=".md" ContentType="text/markdown"/>
  <Default Extension=".vsixmanifest" ContentType="text/xml"/>
</Types>
"""


def _xml_attr(value: str) -> str:
    return escape(value, {'"': "&quot;", "'": "&apos;"})


def build_vsixmanifest(pkg: dict) -> str:
    name = str(pkg["name"])
    version = str(pkg["version"])
    publisher = str(pkg["publisher"])
    display_name = str(pkg.get("displayName") or name)
    description = str(pkg.get("description") or "")
    engine = str((pkg.get("engines") or {}).get("vscode") or "^1.90.0")
    categories = ",".join(str(c) for c in (pkg.get("categories") or ["Other"]))
    tags = ",".join(str(k) for k in (pkg.get("keywords") or []))

    return f"""<?xml version="1.0" encoding="utf-8"?>
<PackageManifest Version="2.0.0" xmlns="http://schemas.microsoft.com/developer/vsx-schema/2011" xmlns:d="http://schemas.microsoft.com/developer/vsx-schema-design/2011">
  <Metadata>
    <Identity Language="en-US" Id="{_xml_attr(name)}" Version="{_xml_attr(version)}" Publisher="{_xml_attr(publisher)}" />
    <DisplayName>{escape(display_name)}</DisplayName>
    <Description xml:space="preserve">{escape(description)}</Description>
    <Tags>{escape(tags)}</Tags>
    <Categories>{escape(categories)}</Categories>
    <GalleryFlags>Public</GalleryFlags>
    <Properties>
      <Property Id="Microsoft.VisualStudio.Code.Engine" Value="{_xml_attr(engine)}" />
      <Property Id="Microsoft.VisualStudio.Code.ExtensionDependencies" Value="" />
      <Property Id="Microsoft.VisualStudio.Code.ExtensionPack" Value="" />
      <Property Id="Microsoft.VisualStudio.Code.ExtensionKind" Value="ui,workspace" />
      <Property Id="Microsoft.VisualStudio.Code.LocalizedLanguages" Value="" />
      <Property Id="Microsoft.VisualStudio.Code.EnabledApiProposals" Value="" />
      <Property Id="Microsoft.VisualStudio.Code.ExecutesCode" Value="true" />
      <Property Id="Microsoft.VisualStudio.Services.GitHubFlavoredMarkdown" Value="true" />
      <Property Id="Microsoft.VisualStudio.Services.Content.Pricing" Value="Free" />
    </Properties>
  </Metadata>
  <Installation>
    <InstallationTarget Id="Microsoft.VisualStudio.Code" />
  </Installation>
  <Dependencies />
  <Assets>
    <Asset Type="Microsoft.VisualStudio.Code.Manifest" Path="extension/package.json" Addressable="true" />
    <Asset Type="Microsoft.VisualStudio.Services.Content.Details" Path="extension/README.md" Addressable="true" />
  </Assets>
</PackageManifest>
"""


def package_vsix(extension_dir: Path = EXTENSION_ROOT, output_path: Path | None = None) -> Path:
    pkg_path = extension_dir / "package.json"
    if not pkg_path.is_file():
        raise FileNotFoundError(f"package.json not found at {pkg_path}")

    pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
    name = str(pkg["name"])
    version = str(pkg["version"])

    if output_path is None:
        dist_dir = extension_dir / "dist"
        dist_dir.mkdir(parents=True, exist_ok=True)
        output_path = dist_dir / f"{name}-{version}.vsix"
    else:
        output_path.parent.mkdir(parents=True, exist_ok=True)

    missing = [rel for rel in PACKAGED_FILES if not (extension_dir / rel).is_file()]
    if missing:
        raise FileNotFoundError(f"Missing required extension files: {', '.join(missing)}")

    manifest_xml = build_vsixmanifest(pkg)

    with zipfile.ZipFile(output_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", CONTENT_TYPES_XML.encode("utf-8"))
        zf.writestr("extension.vsixmanifest", manifest_xml.encode("utf-8"))
        for rel in PACKAGED_FILES:
            src = extension_dir / rel
            arcname = f"extension/{rel.replace(chr(92), '/')}"
            zf.write(src, arcname=arcname)

    return output_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Package CodeWhisper VS Code companion into a .vsix file.")
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional explicit output .vsix file path (defaults to dist/<name>-<version>.vsix).",
    )
    args = parser.parse_args(argv)
    out = package_vsix(EXTENSION_ROOT, args.output)
    print(f"Packaged VSIX: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
