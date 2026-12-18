import errno
from types import SimpleNamespace

import pytest

from hw_genie import container_entrypoint as entrypoint


ROOTLESS_MAP = "0       1000          1\n1     524288      65536\n"
ROOTFUL_MAP = "0          0 4294967295\n"


def test_resolve_drop_ids_skips_non_root():
    called = False

    def stat_fn(_path: str):
        nonlocal called
        called = True
        return SimpleNamespace(st_uid=1000, st_gid=1000)

    assert (
        entrypoint.resolve_drop_ids(
            euid=1000,
            stat_fn=stat_fn,
            uid_map_reader=lambda: ROOTFUL_MAP,
        )
        is None
    )
    assert called is False


def test_resolve_drop_ids_uses_data_directory_owner():
    paths = []

    def stat_fn(path: str):
        paths.append(path)
        return SimpleNamespace(st_uid=1000, st_gid=1001)

    result = entrypoint.resolve_drop_ids(
        "custom-data",
        euid=0,
        stat_fn=stat_fn,
        uid_map_reader=lambda: ROOTFUL_MAP,
    )
    assert result == (1000, 1001)
    assert paths == ["custom-data"]


def test_resolve_drop_ids_rootless_root_owned_directory_keeps_namespace_root():
    result = entrypoint.resolve_drop_ids(
        euid=0,
        stat_fn=lambda _path: SimpleNamespace(st_uid=0, st_gid=0),
        uid_map_reader=lambda: ROOTLESS_MAP,
    )
    assert result is None


def test_resolve_drop_ids_rootless_keep_id_drops_to_mapped_owner():
    result = entrypoint.resolve_drop_ids(
        euid=0,
        stat_fn=lambda _path: SimpleNamespace(st_uid=1000, st_gid=1000),
        uid_map_reader=lambda: ROOTLESS_MAP,
    )
    assert result == (1000, 1000)


def test_resolve_drop_ids_rootful_root_owned_directory_uses_nonroot():
    result = entrypoint.resolve_drop_ids(
        euid=0,
        stat_fn=lambda _path: SimpleNamespace(st_uid=0, st_gid=1000),
        uid_map_reader=lambda: ROOTFUL_MAP,
    )
    assert result == (
        entrypoint.DEFAULT_NONROOT_UID,
        entrypoint.DEFAULT_NONROOT_GID,
    )


def test_resolve_drop_ids_rootless_missing_directory_keeps_namespace_root():
    def stat_fn(_path: str):
        raise FileNotFoundError

    assert (
        entrypoint.resolve_drop_ids(
            euid=0,
            stat_fn=stat_fn,
            uid_map_reader=lambda: ROOTLESS_MAP,
        )
        is None
    )


def test_resolve_drop_ids_rootful_missing_directory_uses_nonroot():
    def stat_fn(_path: str):
        raise FileNotFoundError

    assert entrypoint.resolve_drop_ids(
        euid=0,
        stat_fn=stat_fn,
        uid_map_reader=lambda: ROOTFUL_MAP,
    ) == (
        entrypoint.DEFAULT_NONROOT_UID,
        entrypoint.DEFAULT_NONROOT_GID,
    )


def test_resolve_drop_ids_rootful_root_group_uses_nonroot_gid():
    result = entrypoint.resolve_drop_ids(
        euid=0,
        stat_fn=lambda _path: SimpleNamespace(st_uid=1000, st_gid=0),
        uid_map_reader=lambda: ROOTFUL_MAP,
    )
    assert result == (1000, entrypoint.DEFAULT_NONROOT_GID)


def test_drop_privileges_order_and_arguments(monkeypatch):
    calls = []
    monkeypatch.setattr(
        entrypoint.os,
        "setgroups",
        lambda groups: calls.append(("setgroups", groups)),
    )
    monkeypatch.setattr(
        entrypoint.os,
        "setgid",
        lambda gid: calls.append(("setgid", gid)),
    )
    monkeypatch.setattr(
        entrypoint.os,
        "setuid",
        lambda uid: calls.append(("setuid", uid)),
    )

    entrypoint.drop_privileges(1000, 1001)

    assert calls == [
        ("setgroups", []),
        ("setgid", 1001),
        ("setuid", 1000),
    ]


def test_drop_privileges_ignores_denied_setgroups(monkeypatch):
    calls = []
    monkeypatch.setattr(
        entrypoint.os,
        "setgroups",
        lambda _groups: (_ for _ in ()).throw(PermissionError("deny")),
    )
    monkeypatch.setattr(
        entrypoint.os,
        "setgid",
        lambda gid: calls.append(("setgid", gid)),
    )
    monkeypatch.setattr(
        entrypoint.os,
        "setuid",
        lambda uid: calls.append(("setuid", uid)),
    )

    entrypoint.drop_privileges(1000, 1001, setgroups_reader=lambda: "deny\n")

    assert calls == [("setgid", 1001), ("setuid", 1000)]


def test_drop_privileges_reports_setgroups_failure_when_allowed(monkeypatch):
    monkeypatch.setattr(
        entrypoint.os,
        "setgroups",
        lambda _groups: (_ for _ in ()).throw(PermissionError("denied")),
    )
    monkeypatch.setattr(
        entrypoint.os,
        "setgid",
        lambda _gid: pytest.fail("setgid must not be called"),
    )

    with pytest.raises(SystemExit, match="setgroups failed"):
        entrypoint.drop_privileges(1000, 1001, setgroups_reader=lambda: "allow\n")


@pytest.mark.parametrize("failure_target", ["setgid", "setuid"])
@pytest.mark.parametrize(
    "error",
    [PermissionError("denied"), OSError(errno.EINVAL, "invalid mapping")],
)
def test_drop_privileges_reports_oserror(monkeypatch, failure_target, error):
    calls = []
    monkeypatch.setattr(
        entrypoint.os,
        "setgroups",
        lambda groups: calls.append(("setgroups", groups)),
    )

    def ok_setgid(gid):
        calls.append(("setgid", gid))
        if failure_target == "setgid":
            raise error

    def ok_setuid(uid):
        calls.append(("setuid", uid))
        if failure_target == "setuid":
            raise error

    monkeypatch.setattr(entrypoint.os, "setgid", ok_setgid)
    monkeypatch.setattr(entrypoint.os, "setuid", ok_setuid)

    with pytest.raises(SystemExit, match="cannot drop privileges to 1000:1001"):
        entrypoint.drop_privileges(1000, 1001)

    expected = [("setgroups", []), ("setgid", 1001)]
    if failure_target == "setuid":
        expected.append(("setuid", 1000))
    assert calls == expected


def test_main_rejects_python_version_mismatch(monkeypatch):
    monkeypatch.setenv("HW_GENIE_EXPECTED_PYTHON", "999.999")
    with pytest.raises(SystemExit, match="does not match expected"):
        entrypoint.main(["hw-genie", "auth-server"])


def test_main_accepts_matching_python_version(monkeypatch):
    monkeypatch.setenv(
        "HW_GENIE_EXPECTED_PYTHON",
        f"{entrypoint.sys.version_info.major}.{entrypoint.sys.version_info.minor}",
    )
    calls = []
    monkeypatch.setattr(entrypoint, "resolve_drop_ids", lambda: None)
    monkeypatch.setattr(entrypoint.os.path, "isdir", lambda _path: False)
    monkeypatch.setattr(
        entrypoint.os,
        "execvp",
        lambda file, args: calls.append((file, args)),
    )

    entrypoint.main(["hw-genie", "auth-server"])

    assert calls == [("hw-genie", ["hw-genie", "auth-server"])]


def test_main_execs_command_without_dropping(monkeypatch):
    calls = []
    monkeypatch.setattr(entrypoint, "resolve_drop_ids", lambda: None)
    monkeypatch.setattr(entrypoint.os.path, "isdir", lambda _path: False)
    monkeypatch.setattr(
        entrypoint.os,
        "execvp",
        lambda file, args: calls.append((file, args)),
    )

    entrypoint.main(["hw-genie", "auth-server"])

    assert calls == [("hw-genie", ["hw-genie", "auth-server"])]


def test_main_drops_privileges_before_exec(monkeypatch):
    events = []
    monkeypatch.setattr(entrypoint, "resolve_drop_ids", lambda: (1000, 1001))
    monkeypatch.setattr(
        entrypoint,
        "drop_privileges",
        lambda uid, gid: events.append(("drop", uid, gid)),
    )
    monkeypatch.setattr(entrypoint.os.path, "isdir", lambda _path: False)
    monkeypatch.setattr(
        entrypoint.os,
        "execvp",
        lambda file, args: events.append(("exec", file, args)),
    )

    entrypoint.main(["hw-genie", "multi", "daily"])

    assert events == [
        ("drop", 1000, 1001),
        ("exec", "hw-genie", ["hw-genie", "multi", "daily"]),
    ]


def test_main_reports_unwritable_data_directory(monkeypatch):
    monkeypatch.setattr(entrypoint, "resolve_drop_ids", lambda: None)
    monkeypatch.setattr(entrypoint.os.path, "isdir", lambda _path: True)
    monkeypatch.setattr(entrypoint.os, "access", lambda _path, _mode: False)
    monkeypatch.setattr(
        entrypoint.os,
        "execvp",
        lambda *_args: pytest.fail("execvp must not be called"),
    )

    with pytest.raises(SystemExit, match="not writable"):
        entrypoint.main(["hw-genie", "auth-server"])


def test_main_requires_command():
    with pytest.raises(SystemExit, match="requires a command"):
        entrypoint.main([])
