"""Unit tests for the secret sources (#892).

secret 원천 — 레거시 env 와 스코프별 디렉토리. 값은 전부 가짜이고, 실제 env · .env 를 읽지 않는다.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest
from structlog.testing import capture_logs

from aaestro.config import SecretsConfig
from aaestro.core.errors import AaestroError
from aaestro.runtime import secret_source
from aaestro.runtime.scope import SecretScope
from aaestro.runtime.secret_source import (
    MAX_SECRET_BYTES,
    EnvSecretSource,
    FileSecretSource,
    open_secret_source,
)

GLOBAL, GROUP, LOCAL = SecretScope.GLOBAL, SecretScope.GROUP, SecretScope.LOCAL
FAKE = "fake-value-1234"


def put(root: Path, rel: str, data: bytes | str, mode: int = 0o600) -> Path:
    """원천 안에 비밀 파일 하나를 만든다."""
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode() if isinstance(data, str) else data)
    path.chmod(mode)
    return path


@pytest.fixture(autouse=True)
def private_umask():
    """만드는 디렉토리가 group 쓰기 가능이 되지 않게 — 기본 umask 002 인 환경이 있다."""
    previous = os.umask(0o077)
    yield
    os.umask(previous)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    directory = tmp_path / "secrets"
    directory.mkdir(mode=0o700)
    return directory


def rejected(source: FileSecretSource, scope: SecretScope, owner: str | None, key: str) -> str:
    """거절이 CFG_002 이고 값을 싣지 않는지 확인하고 message 를 돌려준다."""
    with pytest.raises(AaestroError) as exc_info:
        source.value(scope, owner, key)
    err = exc_info.value
    assert err.code == "CFG_002"
    assert FAKE not in str(err)
    assert FAKE not in repr(err.details)
    # 키 이름도 싣지 않는다 — 경로의 키 자리는 가린다 (#386)
    assert key not in err.message
    assert key not in repr(err.details).replace("<key>", "")
    assert err.__cause__ is None or not isinstance(err.__cause__, OSError)
    return err.message


# --- 레거시 env 원천 ------------------------------------------------------------


def test_env_source_excludes_framework_keys():
    source = EnvSecretSource({"SEARCH_API_KEY": FAKE, "AAESTRO_A2A_SIGNING_KEY": FAKE})

    assert source.keys(GLOBAL, None) == {"SEARCH_API_KEY"}
    assert source.keys(GROUP, "research") == {"SEARCH_API_KEY"}
    assert source.value(GROUP, "research", "SEARCH_API_KEY") == FAKE
    with pytest.raises(AaestroError) as exc_info:
        source.value(GLOBAL, None, "AAESTRO_A2A_SIGNING_KEY")
    assert exc_info.value.code == "CFG_002"


def test_env_source_failure_carries_the_index_not_the_key():
    with pytest.raises(AaestroError) as exc_info:
        EnvSecretSource({}).value(GROUP, "research", "sk_live_FAKE", index=2)

    assert exc_info.value.details == {"scope": "group", "group": "research", "index": 2}
    assert "sk_live_FAKE" not in str(exc_info.value)


def test_env_source_local_scope_is_empty():
    source = EnvSecretSource({"SEARCH_API_KEY": FAKE})

    assert source.keys(LOCAL, "writer") == frozenset()
    with pytest.raises(AaestroError):
        source.value(LOCAL, "writer", "SEARCH_API_KEY")


# --- files 원천: 배치 · 읽기 -----------------------------------------------------


def test_file_source_reads_each_scope(root):
    put(root, "global/ORG_KEY", FAKE)
    put(root, "groups/research/SEARCH_API_KEY", FAKE + "-g")
    put(root, "agents/writer/WRITER_KEY", FAKE + "-a")
    source = FileSecretSource(root)

    assert source.value(GLOBAL, None, "ORG_KEY") == FAKE
    assert source.value(GROUP, "research", "SEARCH_API_KEY") == FAKE + "-g"
    assert source.value(LOCAL, "writer", "WRITER_KEY") == FAKE + "-a"


def test_file_source_keys_lists_only_env_names(root):
    put(root, "global/ORG_KEY", FAKE)
    put(root, "global/not-an-env", FAKE)
    put(root, "global/.hidden", FAKE)
    source = FileSecretSource(root)

    assert source.keys(GLOBAL, None) == {"ORG_KEY"}
    assert source.keys(GROUP, "absent") == frozenset()


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (FAKE + "\n", FAKE),
        (FAKE + "\r\n", FAKE),
        (FAKE + "\n\n", FAKE + "\n"),
        (FAKE, FAKE),
        ("line1\nline2\n", "line1\nline2"),
    ],
)
def test_file_source_strips_one_trailing_newline(root, data, expected):
    put(root, "global/KEY", data)

    assert FileSecretSource(root).value(GLOBAL, None, "KEY") == expected


def test_missing_key_is_cfg_002(root):
    put(root, "global/OTHER", FAKE)

    assert (
        rejected(FileSecretSource(root), GLOBAL, None, "KEY") == "secret key is not in the source"
    )


# --- 파일 규칙 ----------------------------------------------------------------


def test_nul_byte_is_rejected(root):
    put(root, "global/KEY", FAKE.encode() + b"\0x")

    assert "NUL" in rejected(FileSecretSource(root), GLOBAL, None, "KEY")


def test_size_limit_boundary(root):
    put(root, "global/AT", b"a" * MAX_SECRET_BYTES)
    put(root, "global/OVER", b"a" * (MAX_SECRET_BYTES + 1))
    source = FileSecretSource(root)

    assert len(source.value(GLOBAL, None, "AT")) == MAX_SECRET_BYTES
    assert "size limit" in rejected(source, GLOBAL, None, "OVER")


def test_non_utf8_is_rejected_without_the_cause(root):
    put(root, "global/KEY", b"\xff\xfe" + FAKE.encode())

    with pytest.raises(AaestroError) as exc_info:
        FileSecretSource(root).value(GLOBAL, None, "KEY")
    assert exc_info.value.code == "CFG_002"
    # 원인 예외가 읽은 바이트를 쥐므로 체인이 끊겨야 한다
    assert exc_info.value.__cause__ is None


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permission bits")
@pytest.mark.parametrize("mode", [0o620, 0o602, 0o660])
def test_writable_by_group_or_others_is_rejected(root, mode):
    put(root, "global/KEY", FAKE, mode=mode)

    assert "writable" in rejected(FileSecretSource(root), GLOBAL, None, "KEY")


def test_readable_by_others_warns_and_passes(root):
    put(root, "global/KEY", FAKE, mode=0o644)

    put(root, "agents/writer/WKEY", FAKE, mode=0o644)
    source = FileSecretSource(root)

    with capture_logs() as logs:
        values = [source.value(GLOBAL, None, "KEY") for _ in range(3)]
        source.value(LOCAL, "writer", "WKEY", index=1)

    assert values == [FAKE] * 3
    warnings = [e for e in logs if e["event"] == "secret file is readable by others"]
    # 경로마다 한 번 — 세 번 읽어도 하나
    assert [w.get("path") for w in warnings] == ["global/<key>", "agents/writer/<key>"]
    assert warnings[1]["agent"] == "writer"
    assert warnings[1]["index"] == 1
    assert "KEY" not in repr(logs).replace("<key>", "")
    assert FAKE not in repr(logs)


def test_directory_is_not_a_regular_file(root):
    (root / "global" / "KEY").mkdir(parents=True)

    rejected(FileSecretSource(root), GLOBAL, None, "KEY")


def test_fifo_is_rejected(root):
    (root / "global").mkdir()
    os.mkfifo(root / "global" / "KEY")

    rejected(FileSecretSource(root), GLOBAL, None, "KEY")


# --- 링크 ---------------------------------------------------------------------


def test_relative_link_inside_the_root_is_followed(root):
    put(root, "global/real", FAKE)
    (root / "global" / "KEY").symlink_to("real")

    assert FileSecretSource(root).value(GLOBAL, None, "KEY") == FAKE


def test_kubernetes_projected_layout_is_followed(root):
    # k8s: ..2026_x/global/KEY, ..data -> ..2026_x, global -> ..data/global
    put(root, "..2026_01_01/global/KEY", FAKE)
    (root / "..data").symlink_to("..2026_01_01")
    (root / "global").symlink_to("..data/global")

    source = FileSecretSource(root)
    assert source.value(GLOBAL, None, "KEY") == FAKE
    assert source.keys(GLOBAL, None) == {"KEY"}


def test_link_leaving_the_root_is_rejected(root, tmp_path):
    put(tmp_path, "outside", FAKE)
    (root / "global").mkdir()
    (root / "global" / "KEY").symlink_to("../../outside")

    assert "leaves" in rejected(FileSecretSource(root), GLOBAL, None, "KEY")


def test_absolute_link_is_rejected_even_inside(root):
    real = put(root, "global/real", FAKE)
    (root / "global" / "KEY").symlink_to(real)

    rejected(FileSecretSource(root), GLOBAL, None, "KEY")


def test_chain_through_an_outside_link_is_rejected(root, tmp_path):
    # 나갔다 돌아오는 체인 — 최종 경로는 루트 안이지만 밖의 이름에 기댄다
    put(root, "global/real", FAKE)
    (tmp_path / "hop").symlink_to(root / "global" / "real")
    (root / "global" / "KEY").symlink_to("../../hop")

    rejected(FileSecretSource(root), GLOBAL, None, "KEY")


def test_link_loop_is_rejected(root):
    (root / "global").mkdir()
    (root / "global" / "KEY").symlink_to("OTHER")
    (root / "global" / "OTHER").symlink_to("KEY")

    rejected(FileSecretSource(root), GLOBAL, None, "KEY")


def test_dangling_link_is_rejected(root):
    (root / "global").mkdir()
    (root / "global" / "KEY").symlink_to("nowhere")

    rejected(FileSecretSource(root), GLOBAL, None, "KEY")


def test_scope_directory_link_leaving_the_root_is_rejected(root, tmp_path):
    put(tmp_path, "elsewhere/KEY", FAKE)
    (root / "global").symlink_to(tmp_path / "elsewhere")

    rejected(FileSecretSource(root), GLOBAL, None, "KEY")


# --- 디렉토리 권한 --------------------------------------------------------------


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permission bits")
@pytest.mark.parametrize("mode", [0o770, 0o707, 0o1777])
def test_writable_scope_directory_is_rejected(root, mode):
    put(root, "groups/research/KEY", FAKE)
    (root / "groups" / "research").chmod(mode)
    source = FileSecretSource(root)

    assert "directory is writable" in rejected(source, GROUP, "research", "KEY")
    with pytest.raises(AaestroError) as exc_info:
        source.keys(GROUP, "research")
    assert exc_info.value.code == "CFG_002"


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permission bits")
def test_writable_middle_directory_is_rejected(root):
    put(root, "groups/research/KEY", FAKE)
    (root / "groups").chmod(0o770)

    assert "directory is writable" in rejected(FileSecretSource(root), GROUP, "research", "KEY")


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permission bits")
def test_writable_directory_behind_a_link_is_rejected(root):
    # k8s 구조에서 링크가 가리키는 실제 디렉토리가 쓰기 가능하면 바꿔 끼울 수 있다
    put(root, "..2026_01_01/global/KEY", FAKE)
    (root / "..data").symlink_to("..2026_01_01")
    (root / "global").symlink_to("..data/global")
    (root / "..2026_01_01" / "global").chmod(0o770)

    assert "directory is writable" in rejected(FileSecretSource(root), GLOBAL, None, "KEY")


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permission bits")
def test_writable_directory_in_a_link_hop_is_rejected(root):
    # 체인 중간 홉의 디렉토리 — 최종 파일의 조상이 아니어도 이름을 찾는 자리다
    put(root, "store/real", FAKE)
    (root / "hops").mkdir()
    (root / "hops" / "mid").symlink_to("../store/real")
    (root / "global").mkdir()
    (root / "global" / "KEY").symlink_to("../hops/mid")
    (root / "hops").chmod(0o770)

    assert "directory is writable" in rejected(FileSecretSource(root), GLOBAL, None, "KEY")


@pytest.mark.parametrize("mode", [0o700, 0o750, 0o755])
def test_private_directories_pass(root, mode):
    put(root, "agents/writer/KEY", FAKE)
    for directory in (root / "agents", root / "agents" / "writer"):
        directory.chmod(mode)

    assert FileSecretSource(root).value(LOCAL, "writer", "KEY") == FAKE


# --- 이름 탈출 -----------------------------------------------------------------


@pytest.mark.parametrize("key", ["..", "../KEY", "a/b", "", "KEY\n", "1KEY"])
def test_key_that_is_not_an_env_name_is_rejected(root, key):
    put(root, "global/KEY", FAKE)

    with pytest.raises(AaestroError) as exc_info:
        FileSecretSource(root).value(GLOBAL, None, key)
    assert exc_info.value.code == "CFG_002"
    assert exc_info.value.details == {"scope": "global"}  # 받은 이름은 싣지 않는다


@pytest.mark.parametrize("owner", ["..", "a/b", "../agents/x", "Writer", None])
def test_owner_that_is_not_a_name_is_rejected(root, owner):
    put(root, "agents/writer/KEY", FAKE)

    with pytest.raises(AaestroError) as exc_info:
        FileSecretSource(root).value(LOCAL, owner, "KEY")
    assert exc_info.value.code == "CFG_002"
    assert set(exc_info.value.details) == {"scope"}


def test_global_with_an_owner_is_rejected(root):
    put(root, "global/KEY", FAKE)

    rejected(FileSecretSource(root), GLOBAL, "writer", "KEY")


# --- 기동 확인 ----------------------------------------------------------------


def files(directory: Path) -> SecretsConfig:
    return SecretsConfig(source="files", dir=str(directory))


def test_open_env_source_warns_once(tmp_path):
    with capture_logs() as logs:
        source = open_secret_source(SecretsConfig(), repo_root=tmp_path, environ={"K": FAKE})

    assert isinstance(source, EnvSecretSource)
    assert [e["event"] for e in logs] == [
        "legacy env secret source is deprecated, set runtime.secrets.source to files"
    ]


def test_open_files_source(tmp_path, root):
    repo = tmp_path / "repo"
    repo.mkdir()
    put(root, "global/KEY", FAKE)

    source = open_secret_source(files(root), repo_root=repo, environ={})

    assert source.value(GLOBAL, None, "KEY") == FAKE


@pytest.mark.parametrize("where", ["inside", "contains"])
def test_open_rejects_dir_overlapping_the_repository(tmp_path, where):
    repo = tmp_path / "repo"
    (repo / "secrets").mkdir(parents=True, mode=0o700)
    directory = repo / "secrets" if where == "inside" else tmp_path

    with pytest.raises(AaestroError) as exc_info:
        open_secret_source(files(directory), repo_root=repo, environ={})
    assert exc_info.value.code == "CFG_001"


def test_open_rejects_missing_or_non_directory(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    put(tmp_path, "file", FAKE)

    for directory in (tmp_path / "absent", tmp_path / "file"):
        with pytest.raises(AaestroError) as exc_info:
            open_secret_source(files(directory), repo_root=repo, environ={})
        assert exc_info.value.code == "CFG_001"


def test_open_rejects_dir_writable_by_others(tmp_path, root):
    repo = tmp_path / "repo"
    repo.mkdir()
    root.chmod(0o777)

    with pytest.raises(AaestroError) as exc_info:
        open_secret_source(files(root), repo_root=repo, environ={})
    assert exc_info.value.code == "CFG_001"


# --- 파일시스템 오류 ------------------------------------------------------------


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permission bits")
@pytest.mark.parametrize("blocked", ["groups", "groups/research"])
def test_unreadable_directory_is_cfg_002_not_a_raw_os_error(root, blocked):
    put(root, "groups/research/KEY", FAKE)
    (root / blocked).chmod(0o000)
    source = FileSecretSource(root)
    try:
        for call in (
            lambda: source.value(GROUP, "research", "KEY"),
            lambda: source.keys(GROUP, "research"),
        ):
            with pytest.raises(AaestroError) as exc_info:
                call()
            err = exc_info.value
            assert err.code == "CFG_002"
            assert err.details["cause"] == "PermissionError"
            assert err.details["path"].startswith("groups")
            # OSError 의 문자열은 키 이름이 든 경로를 싣는다 — 체인을 끊는다
            assert err.__cause__ is None
            assert err.__context__ is None
            assert "KEY" not in repr(err.details).replace("<key>", "")
    finally:
        (root / blocked).chmod(0o700)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permission bits")
def test_unreadable_file_is_cfg_002(root):
    put(root, "global/KEY", FAKE, mode=0o000)

    message = rejected(FileSecretSource(root), GLOBAL, None, "KEY")

    assert message == "secret source cannot be read"


# --- 소유자 (2026-12-03 결정) -----------------------------------------------------


def test_trusted_owner_is_root_or_this_user(monkeypatch):
    monkeypatch.setattr(secret_source.os, "geteuid", lambda: 4242)

    assert secret_source._trusted_owner(0)
    assert secret_source._trusted_owner(4242)
    assert not secret_source._trusted_owner(4243)


def _as_foreign_owner(monkeypatch) -> None:
    """모든 소유자 확인이 0 도 euid 도 아닌 uid 를 보게 한다 — root 로 돌려도 결정적이다."""
    euid, foreign = 4242, 4243
    monkeypatch.setattr(secret_source.os, "geteuid", lambda: euid)
    for name in ("stat", "lstat"):
        real = getattr(Path, name)

        def foreign_stat(self, *args, _real=real, **kwargs):
            fields = list(_real(self, *args, **kwargs))
            fields[4] = foreign  # st_uid
            return os.stat_result(fields)

        monkeypatch.setattr(Path, name, foreign_stat)


def test_directory_owned_by_someone_else_is_rejected(root, monkeypatch):
    put(root, "global/KEY", FAKE)
    source = FileSecretSource(root)
    # 이 사용자가 만든 트리를 "남의 것" 으로 보이게 — root 여부와 무관하게 결정적으로
    _as_foreign_owner(monkeypatch)

    assert "not owned" in rejected(source, GLOBAL, None, "KEY")
    with pytest.raises(AaestroError):
        source.keys(GLOBAL, None)


def test_file_owned_by_someone_else_is_rejected(root, monkeypatch):
    put(root, "global/KEY", FAKE)
    real_fstat = os.fstat

    def foreign_fstat(fd: int) -> os.stat_result:
        fields = list(real_fstat(fd))
        fields[4] = 4243  # st_uid — 0 도 euid 도 아니게
        return os.stat_result(fields)

    monkeypatch.setattr(secret_source.os, "fstat", foreign_fstat)

    assert "file is not owned" in rejected(FileSecretSource(root), GLOBAL, None, "KEY")


def _foreign_regular_files(monkeypatch) -> None:
    """정규 파일의 lstat 만 남의 uid 를 보게 한다 — 루트 · 스코프 디렉토리는 이 사용자 것이다."""
    real_lstat = os.lstat

    def foreign_lstat(path, *args, **kwargs):
        info = real_lstat(path, *args, **kwargs)
        if not stat.S_ISREG(info.st_mode):
            return info
        fields = list(info)
        fields[4] = 4243  # st_uid — 0 도 euid 도 아니게
        return os.stat_result(fields)

    monkeypatch.setattr(secret_source.os, "lstat", foreign_lstat)


@pytest.mark.parametrize("linked", [False, True])
def test_check_rejects_a_file_owned_by_someone_else(root, monkeypatch, linked):
    # 배포 검증은 값을 읽지 않는다 — 계획된 키의 파일 소유자는 check 가 본다
    if linked:
        put(root, "global/real", FAKE)
        (root / "global" / "KEY").symlink_to("real")
    else:
        put(root, "global/KEY", FAKE)
    _foreign_regular_files(monkeypatch)
    source = FileSecretSource(root)

    # keys 는 이름만 본다 — 쓰지 않는 키의 파일이 깨져도 계획이 막히지 않게
    assert source.keys(GLOBAL, None) == {"KEY"} | ({"real"} if linked else set())
    with pytest.raises(AaestroError) as exc_info:
        source.check(GLOBAL, None, "KEY", index=0)

    err = exc_info.value
    assert err.code == "CFG_002"
    assert err.message == "secret file is not owned by root or this user"
    # CLI · 배포 검증이 호스트 따라 갈리는 실패로 가르는 표지
    assert err.details["untrusted_owner"] is True
    assert err.details["index"] == 0
    assert "KEY" not in repr(err.details) + str(err)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permission bits")
def test_check_rejects_a_file_writable_by_others(root):
    put(root, "global/KEY", FAKE, mode=0o620)
    source = FileSecretSource(root)

    assert source.keys(GLOBAL, None) == {"KEY"}
    with pytest.raises(AaestroError) as exc_info:
        source.check(GLOBAL, None, "KEY")

    assert exc_info.value.code == "CFG_002"
    assert exc_info.value.message == "secret file is writable by group or others"
    assert "untrusted_owner" not in exc_info.value.details


def test_check_does_not_read_the_value(root, monkeypatch):
    # 내용 (크기 · NUL · UTF-8) 은 기동의 value 가 본다 — check 는 열지 않는다
    put(root, "global/KEY", b"\0" * (MAX_SECRET_BYTES + 1))

    def no_open(*args, **kwargs):
        raise AssertionError("check must not open the file")

    monkeypatch.setattr(secret_source.os, "open", no_open)

    FileSecretSource(root).check(GLOBAL, None, "KEY")


def test_check_missing_key_is_cfg_002(root):
    (root / "global").mkdir(mode=0o700)

    with pytest.raises(AaestroError, match="not in the source"):
        FileSecretSource(root).check(GLOBAL, None, "KEY")


def test_env_source_check_is_a_no_op():
    EnvSecretSource({}).check(GLOBAL, None, "ANY")


def test_root_owned_by_someone_else_is_cfg_001(tmp_path, root, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _as_foreign_owner(monkeypatch)

    with pytest.raises(AaestroError) as exc_info:
        open_secret_source(files(root), repo_root=repo, environ={})
    assert exc_info.value.code == "CFG_001"
    assert "not owned" in exc_info.value.message


def test_kubernetes_sticky_world_writable_root_is_rejected(tmp_path, root):
    # 2026-12-03 결정: k8s 의 1777 루트는 받지 않는다 (안내는 #894)
    repo = tmp_path / "repo"
    repo.mkdir()
    put(root, "..2026_01_01/global/KEY", FAKE)
    (root / "..data").symlink_to("..2026_01_01")
    (root / "global").symlink_to("..data/global")
    root.chmod(0o1777)

    with pytest.raises(AaestroError) as exc_info:
        open_secret_source(files(root), repo_root=repo, environ={})
    assert exc_info.value.code == "CFG_001"
    assert "directory is writable" in rejected(FileSecretSource(root), GLOBAL, None, "KEY")


# --- keys() 가 나열하는 것 -------------------------------------------------------


def test_keys_lists_regular_files_and_inside_links_only(root, tmp_path):
    put(root, "global/FILE_KEY", FAKE)
    put(root, "global/real", FAKE)
    (root / "global" / "LINK_KEY").symlink_to("real")
    (root / "global" / "DIR_KEY").mkdir()
    os.mkfifo(root / "global" / "FIFO_KEY")
    put(tmp_path, "outside", FAKE)
    (root / "global" / "OUT_KEY").symlink_to("../../outside")
    (root / "global" / "DANGLING_KEY").symlink_to("nowhere")
    (root / "global" / "DIRLINK_KEY").symlink_to("DIR_KEY")

    assert FileSecretSource(root).keys(GLOBAL, None) == {"FILE_KEY", "LINK_KEY", "real"}


# --- 링크 대상 이름 가리기 · 원인 체인 (#892 리뷰) ---------------------------------

LEAKY_NAME = "sk_live_FAKE"


def test_link_target_file_name_is_masked_in_the_other_readable_warning(root):
    put(root, f"global/{LEAKY_NAME}", FAKE, mode=0o644)
    (root / "global" / "KEY").symlink_to(LEAKY_NAME)

    with capture_logs() as logs:
        FileSecretSource(root).value(GLOBAL, None, "KEY")

    warnings = [e for e in logs if e["event"] == "secret file is readable by others"]
    assert [w["path"] for w in warnings] == ["global/<key>"]
    assert LEAKY_NAME not in repr(logs)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permission bits")
def test_link_target_file_name_is_masked_in_os_error_details(root):
    put(root, f"global/{LEAKY_NAME}", FAKE, mode=0o000)
    (root / "global" / "KEY").symlink_to(LEAKY_NAME)

    with pytest.raises(AaestroError) as exc_info:
        FileSecretSource(root).value(GLOBAL, None, "KEY")

    err = exc_info.value
    assert err.code == "CFG_002"
    assert err.details["path"] == "global/<key>"
    assert LEAKY_NAME not in repr(err.details) + str(err)


@pytest.mark.parametrize("target", ["nowhere", "../../outside"])
def test_link_validation_error_drops_the_cause_and_context(root, target):
    (root / "global").mkdir()
    (root / "global" / "KEY").symlink_to(target)

    with pytest.raises(AaestroError) as exc_info:
        FileSecretSource(root).value(GLOBAL, None, "KEY")

    # 원인 SkillViolation 이 키 이름이 든 위치를 쥔다 — 체인을 모두 끊는다
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
