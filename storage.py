"""Read-only discovery of existing host mounts. Never mount or elevate privileges."""
import json
import subprocess
from pathlib import Path

def mounted_storage():
    try:
        result = subprocess.run(["findmnt", "--json", "--list", "--output", "TARGET,FSTYPE"],
                                capture_output=True, text=True, timeout=5, check=True)
        mounts = json.loads(result.stdout).get("filesystems", [])
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    supported = {"cifs", "smb3", "nfs", "nfs4", "ext4", "xfs", "btrfs", "zfs",
                 "ntfs", "ntfs3", "exfat", "fuse.sshfs", "fuseblk"}
    return [{"path": m["target"], "type": m["fstype"]}
            for m in mounts if m.get("fstype") in supported
            and m.get("target") and m["target"] != "/"]

def candidates(prefix, mounts, samples):
    """Suggest roots only when real sample paths exist with expected sizes."""
    if not samples:
        return []
    leaf = prefix.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    if leaf in ("", ".", ".."):
        return []
    base = prefix.replace("\\", "/").rstrip("/") + "/"
    found = {}
    for mount in mounts:
        for candidate in (Path(mount["path"]), Path(mount["path"]) / leaf):
            root = candidate.resolve()
            try:
                for name, size in samples:
                    name = name.replace("\\", "/")
                    if not name.startswith(base) or size is None:
                        break
                    path = (root / name[len(base):]).resolve()
                    if not path.is_relative_to(root) or not path.is_file() or path.stat().st_size != size:
                        break
                else:
                    found[str(root)] = {"path": str(root), "type": mount["type"]}
            except OSError:
                continue
    return list(found.values())
