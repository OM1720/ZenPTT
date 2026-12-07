"""Stream the retained diagnostics to an operator over docker exec."""

import io
import json
import subprocess
import sys
import tarfile

from .settings import Settings


def main():
    directory = Settings().diagnostics_directory
    status = json.loads(subprocess.check_output([sys.executable, "-m", "app.diagnostic_policy", "status"]))

    def inventory():
        files = {}
        for path in (*directory.glob("*.json"), *directory.glob("*.log")):
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue
            files[path] = (stat.st_mtime_ns, stat.st_size)
        return files

    before = inventory()
    omitted = []
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|gz") as archive:
        for folder in ("diagnostics", "services"):
            entry = tarfile.TarInfo(folder)
            entry.type = tarfile.DIRTYPE
            entry.mode = 0o700
            archive.addfile(entry)
        for path, (received, size) in sorted(before.items(), key=lambda item: (item[1][0], item[0].name)):
            folder = "diagnostics" if path.suffix == ".json" else "services"
            try:
                stream = path.open("rb")
            except FileNotFoundError:
                omitted.append(path.name)
                continue
            with stream:
                entry = tarfile.TarInfo(f"{folder}/{path.name}")
                entry.size = size
                entry.mtime = received // 10**9
                entry.mode = 0o600
                archive.addfile(entry, stream)
        status["snapshotChanged"] = inventory() != before
        status["omitted"] = omitted
        status["complete"] = not (status["snapshotChanged"] or omitted or status["gaps"])
        manifest = json.dumps(status, indent=2).encode() + b"\n"
        manifested = tarfile.TarInfo("summary.txt")
        manifested.size = len(manifest)
        manifested.mode = 0o600
        archive.addfile(manifested, io.BytesIO(manifest))


if __name__ == "__main__":
    main()
