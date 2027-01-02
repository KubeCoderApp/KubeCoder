"""Writes the address the controller found for KubeCoder into the manual and the desktop extension.

    follow_own_address.py <controller> <seconds> [<built> <served manual> <staged> <served desktop>]

It asks the controller's ``GET /address`` every so many seconds for as long as the container runs,
and after each change runs the two scripts that wrote both at container start, with the address in
KUBECODER_EXTERNAL_BASE_URL. The directories are those scripts' own arguments, in their order; the
image passes none and they take their defaults.

An answer that there is no address is followed like any other: the scripts then write what an
instance without one serves. No answer changes nothing: the controller starts later than this
container, and restarts without it.

60-follow-own-address.sh starts this. Standard library only: the image carries a bare python3.
"""

import json
import os
import subprocess
import sys
import time
import urllib.request
from http.client import HTTPException
from pathlib import Path

HERE = Path(__file__).resolve().parent
MANUAL_SCRIPT = HERE / "40-substitute-manual-origin.sh"
DESKTOP_SCRIPT = HERE / "50-publish-desktop-extension.sh"


def log(message: str) -> None:
    print(f"{Path(__file__).name}: {message}", flush=True)


def own_address(controller: str) -> str:
    """The address the controller is reached at, empty while it has none."""
    with urllib.request.urlopen(f"{controller}/address", timeout=10) as answer:
        return json.load(answer)["baseUrl"] or ""


def write(address: str, directories: list[str]) -> None:
    env = os.environ | {"KUBECODER_EXTERNAL_BASE_URL": address}
    # Each succeeds whatever it meets, and says so itself; only one that was killed is run again.
    subprocess.run([MANUAL_SCRIPT, *directories[:2]], env=env, check=True)
    subprocess.run([DESKTOP_SCRIPT, *directories[2:]], env=env, check=True)


def main() -> None:
    controller, seconds, *directories = sys.argv[1:]
    # Container start wrote both without an address.
    written = ""
    failing = False
    while True:
        try:
            address = own_address(controller)
            if address != written:
                log(f"KubeCoder's own address is now {address or 'unknown'}")
                write(address, directories)
                written = address
            failing = False
        except (OSError, HTTPException, ValueError, subprocess.CalledProcessError) as exc:
            # Nothing starts this process a second time. One line a row: the controller's own start
            # takes minutes.
            if not failing:
                log(f"trying again every {seconds} seconds after: {exc}")
            failing = True
        time.sleep(float(seconds))


if __name__ == "__main__":
    main()
