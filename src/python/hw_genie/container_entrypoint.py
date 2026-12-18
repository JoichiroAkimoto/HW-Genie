"""Container entrypoint that matches the process UID to the data directory.

The image starts as root (``USER 0:0`` in the Dockerfile) so this entrypoint
can inspect the runtime user namespace. For rootful Docker/Podman it drops
privileges to the owner of the bind-mounted data directory so files remain
writable by the host user. When a rootful
container sees a root-owned data directory (for example a missing bind mount
directory auto-created by the daemon), it drops to the image's nonroot user
(uid/gid 65532) instead of running the app as root.

Rootless Podman and rootless Docker map container root to the invoking host
user, so the data directory appears owned by root (or by the mapped host user
with a keep-id userns). A non-root invocation such as ``docker run --user`` is
left untouched.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Sequence

DATA_DIR = "/app/data"
DEFAULT_NONROOT_UID = 65532
DEFAULT_NONROOT_GID = 65532


def _read_uid_map() -> str:
    try:
        with open("/proc/self/uid_map", encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return ""


def _read_setgroups() -> str:
    try:
        with open("/proc/self/setgroups", encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return ""


def _is_rootless_userns(uid_map_text: str) -> bool:
    """True when container uid 0 maps to a non-root host uid."""
    for line in uid_map_text.splitlines():
        fields = line.split()
        if len(fields) != 3:
            continue
        try:
            inside, outside, length = (int(field) for field in fields)
        except ValueError:
            continue
        if length > 0 and inside <= 0 < inside + length:
            return outside != 0
    return False


def resolve_drop_ids(
    data_dir: str = DATA_DIR,
    *,
    euid: int | None = None,
    stat_fn: Callable[[str], os.stat_result] = os.stat,
    uid_map_reader: Callable[[], str] = _read_uid_map,
) -> tuple[int, int] | None:
    """Return the UID/GID to drop to, or ``None`` if no drop is needed."""
    current_euid = os.geteuid() if euid is None else euid
    if current_euid != 0:
        return None
    rootless = _is_rootless_userns(uid_map_reader())
    try:
        st = stat_fn(data_dir)
    except OSError:
        if rootless:
            return None
        return DEFAULT_NONROOT_UID, DEFAULT_NONROOT_GID

    if rootless:
        # Container root already maps to the host user unless a keep-id
        # mapping makes the bind-mounted directory owned by a different uid.
        if st.st_uid == 0:
            return None
        return st.st_uid, st.st_gid

    # Rootful userns: never keep real root for a root-owned directory; the
    # image's nonroot user (uid/gid 65532) matches an unbind-mounted /app/data.
    if st.st_uid == 0:
        return DEFAULT_NONROOT_UID, DEFAULT_NONROOT_GID
    gid = st.st_gid if st.st_gid != 0 else DEFAULT_NONROOT_GID
    return st.st_uid, gid


def drop_privileges(
    uid: int,
    gid: int,
    *,
    setgroups_reader: Callable[[], str] = _read_setgroups,
) -> None:
    """Drop supplementary groups and switch to ``uid``/``gid``."""
    try:
        os.setgroups([])
    except PermissionError as exc:
        # User namespaces with /proc/self/setgroups = deny cannot clear
        # supplementary groups; gid/uid dropping still works where mapped.
        # Any other failure must not leave supplementary groups behind.
        if setgroups_reader().strip() != "deny":
            raise SystemExit(
                f"container entrypoint: cannot drop privileges: "
                f"setgroups failed: {exc}"
            ) from None
    try:
        os.setgid(gid)
        os.setuid(uid)
    except OSError as exc:
        raise SystemExit(
            f"container entrypoint: cannot drop privileges to {uid}:{gid}: {exc}"
        ) from None


def check_python_version() -> None:
    """Fail fast when the runtime Python minor version differs from the image build."""
    expected = os.environ.get("HW_GENIE_EXPECTED_PYTHON", "").strip()
    if not expected:
        return
    actual = f"{sys.version_info.major}.{sys.version_info.minor}"
    if actual != expected:
        raise SystemExit(
            f"container entrypoint: runtime Python {actual} does not match "
            f"expected {expected}; update PYTHON_VERSION and runtime base "
            "image/paths together."
        )


def main(argv: Sequence[str] | None = None) -> None:
    """Drop privileges when needed and execute the requested command."""
    args = list(sys.argv[1:] if argv is None else argv)
    check_python_version()
    if not args:
        raise SystemExit("container entrypoint requires a command")
    target = resolve_drop_ids()
    if target is not None:
        drop_privileges(*target)
    if os.path.isdir(DATA_DIR) and not os.access(DATA_DIR, os.W_OK):
        raise SystemExit(
            f"container entrypoint: {DATA_DIR} is not writable by uid "
            f"{os.geteuid()}:{os.getegid()}; create it owned by the host user "
            f"(e.g. mkdir -p data) or fix ownership with chown."
        )
    os.execvp(args[0], args)


if __name__ == "__main__":
    main()
