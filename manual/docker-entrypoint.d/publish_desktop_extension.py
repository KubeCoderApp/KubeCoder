"""Copies the packaged desktop extension to where it is served, with this instance's address in it.

    publish_desktop_extension.py <staged directory> <served directory>

The address is KUBECODER_EXTERNAL_BASE_URL. It replaces the example address in the defaults of the
two settings that hold one; every other byte of every file in the package stays what the build made.
50-publish-desktop-extension.sh runs this and clears the served directory when it fails.

Standard library only: the image carries a bare python3.
"""

import json
import os
import shutil
import sys
import zipfile
from pathlib import Path

PACKAGE_JSON = "extension/package.json"
CONTROLLER_URL = "kubecoderDesktop.controllerUrl"
UPDATE_MANIFEST_URL = "kubecoderDesktop.updateManifestUrl"


def with_address(package_json: bytes, address: str) -> bytes:
    """The extension's manifest with ``address`` as the origin both settings default to."""
    package = json.loads(package_json)
    settings = package["contributes"]["configuration"]["properties"]
    example = settings[CONTROLLER_URL]["default"]
    update_path = settings[UPDATE_MANIFEST_URL]["default"].removeprefix(example)
    settings[CONTROLLER_URL]["default"] = address
    settings[UPDATE_MANIFEST_URL]["default"] = address + update_path
    # The form vsce writes it in, so nothing but the two values differs.
    return json.dumps(package, ensure_ascii=False, indent=2).encode()


def main() -> None:
    staged, served = Path(sys.argv[1]), Path(sys.argv[2])
    address = os.environ.get("KUBECODER_EXTERNAL_BASE_URL", "").rstrip("/")
    if not address:
        sys.exit("KUBECODER_EXTERNAL_BASE_URL names no address for the desktop extension")

    vsix = json.loads((staged / "latest.json").read_text())["url"]
    served.mkdir()
    with (
        zipfile.ZipFile(staged / vsix) as built,
        zipfile.ZipFile(served / vsix, "w") as offered,
    ):
        for entry in built.infolist():
            content = built.read(entry)
            if entry.filename == PACKAGE_JSON:
                content = with_address(content, address)
            offered.writestr(entry, content)
    # Last, since this is the file that leads an installed extension to the package.
    shutil.copyfile(staged / "latest.json", served / "latest.json")


if __name__ == "__main__":
    main()
