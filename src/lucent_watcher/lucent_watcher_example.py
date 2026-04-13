"""
This script demonstrates how to set up a Lucent Watcher service.
"""

import logging
from pathlib import Path

from lucent.lucent_example_config import Convention, codex

from lucent_watcher import Watcher, WatcherProtocol


def main():
    # First, define which directories should be monitored
    dirs = [Path("D:/monitor_me")]

    # If you have a project root defined in your Codex, good for you!
    project_root = Path(codex.convs.project_root.format({"project": "myAwesomeProject"}))
    dirs.append(project_root)

    # Please note that directory monitoring is recursive.
    # The following example will be ignored because it is already a child of "D:/monitor_me".
    dirs.append(Path("D:/monitor_me/subfolder"))

    # Now we can create a Watcher object.
    # It uses the Codex as a scope to determine what should and should not be monitored within the provided directories.
    watcher = Watcher(codex=codex, watch_dirs=dirs)

    # We can now create a WatcherProtocol.
    # This one will run a custom callback when a Maya file is created.
    def created_asset_maya_file(path: Path, convention: Convention, fields: dict[str, str]):
        print("Asset Maya file created")
        print(f"- Path : {path}")
        print(f"- Convention : {convention}")
        print(f"- Fields : {fields}")

    protocol = WatcherProtocol(codex.convs.asset_maya_file, on_created=created_asset_maya_file)
    watcher.register(protocol)

    # Callbacks can also be used to handle files being deleted or moved/renamed.
    # Note that the "on_moved" callback has more arguments, because it needs to handle both the source and destination.
    def deleted_asset_maya_file(path: Path, convention: Convention, fields: dict[str, str]):
        print(f"The file {path.name} was deleted")

    def moved_asset_maya_file(
        src: Path,
        dst: Path,
        src_convention: Convention,
        dst_convention: Convention,
        src_fields: dict[str, str],
        dst_fields: dict[str, str],
    ):
        print(f"The file {src.name} was moved to {dst}")
        print(f"{src_convention.name} -> {dst_convention.name}")
        print(src_fields)
        print(dst_fields)

    protocol = WatcherProtocol(
        codex.convs.asset_maya_file,
        on_created=created_asset_maya_file,
        on_deleted=deleted_asset_maya_file,
        on_moved=moved_asset_maya_file,
    )
    watcher.register(protocol)

    # <WARNING>
    # Conceptually, moving a file is equivalent to deleting it and creating it elsewhere.
    # If the "on_moved" callback is not defined, the "on_created" and "on_deleted" callbacks will be triggered instead.
    # Therefore, define "on_moved" when you need explicit control over files that are relocated rather than newly
    # created/deleted.

    # Finally, start the watcher to begin monitoring directories.
    watcher.start()


def _main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-4s  %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    main()


if __name__ == "__main__":
    _main()
