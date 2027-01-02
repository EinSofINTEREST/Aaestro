"""Unit tests for manifest and group schemas."""

from __future__ import annotations

from urllib.parse import urlsplit

import pytest
import yaml
from pydantic import ValidationError

from aaestro.catalog import parse_declaration
from aaestro.core.errors import AaestroError, field_problems
from aaestro.core.manifest import (
    MAX_VOLUME_NAME_LENGTH,
    RESERVED_GLOBAL_GROUP,
    AgentManifest,
    AgentMetadata,
    CeilingMemory,
    GroupManifest,
    GroupQuotas,
    McpServerSpec,
    McpSidecar,
    MemorySpaceRef,
    Metadata,
    ModelConfig,
    ModelOverride,
    ModuleRef,
    ParsedModuleRef,
    ResourceSpec,
    VolumeSpec,
    agent_volume_name,
    ascii_host,
    group_artifact_volume_name,
    sidecar_host,
    sidecar_url,
    with_ascii_host,
)
from tests.fixtures.builders import make_manifest, manifest_dict


def test_minimal_manifest_is_valid():
    manifest = make_manifest()

    assert manifest.name == "test-agent"
    assert manifest.spec.model.name == "claude-sonnet-5"


def test_manifest_is_frozen():
    manifest = make_manifest()

    with pytest.raises(ValidationError):
        manifest.metadata.name = "other"  # type: ignore[misc]


def test_group_defaults_to_global_when_undeclared():
    manifest = make_manifest()

    assert manifest.metadata.group is None
    assert manifest.group == RESERVED_GLOBAL_GROUP


def test_declaring_reserved_global_group_is_rejected():
    """`group: global` 직접 선언 금지 — 01-architecture.md Group Rules 1."""
    with pytest.raises(ValidationError, match="reserved"):
        make_manifest(metadata={"name": "a", "version": "0.1.0", "group": "global"})


def test_explicit_group_membership_is_accepted():
    manifest = make_manifest(metadata={"name": "a", "version": "0.1.0", "group": "research"})

    assert manifest.group == "research"


@pytest.mark.parametrize("name", ["Test-Agent", "test_agent", "테스트", "-agent", "agent-"])
def test_invalid_agent_names_are_rejected(name):
    with pytest.raises(ValidationError):
        make_manifest(metadata={"name": name, "version": "0.1.0"})


@pytest.mark.parametrize("version", ["1.0", "v1.0.0", "1.0.0-rc1", "latest"])
def test_non_semver_versions_are_rejected(version):
    with pytest.raises(ValidationError):
        make_manifest(metadata={"name": "a", "version": version})


@pytest.mark.parametrize(
    "ref",
    [
        "promptsets/test@latest",
        "promptsets/test",
        "test@0.1.0",
        "unknown/test@0.1.0",
        "skillsets/test@0.1.0",  # promptset 필드에 skillset ref
    ],
)
def test_invalid_promptset_refs_are_rejected(ref):
    with pytest.raises(ValidationError):
        make_manifest(
            spec={
                "model": {"provider": "anthropic", "name": "claude-sonnet-5"},
                "promptset": {"ref": ref},
            }
        )


def test_skillset_field_rejects_non_skillset_ref():
    with pytest.raises(ValidationError, match="skillset ref"):
        make_manifest(
            spec={
                "model": {"provider": "anthropic", "name": "claude-sonnet-5"},
                "promptset": {"ref": "promptsets/test@0.1.0"},
                "skillsets": [{"ref": "promptsets/other@0.1.0"}],
            }
        )


def _spec_with(**extra):
    return {
        "model": {"provider": "anthropic", "name": "claude-sonnet-5"},
        "promptset": {"ref": "promptsets/test@0.1.0"},
        **extra,
    }


def test_stdio_mcp_server_requires_command():
    with pytest.raises(ValidationError, match="requires 'command'"):
        make_manifest(spec=_spec_with(mcp={"servers": [{"name": "fs", "transport": "stdio"}]}))


def test_stdio_mcp_server_rejects_shell_command():
    """셸 문자열 실행 금지 — 03-protocol-integration.md MCP Rules 5."""
    with pytest.raises(ValidationError, match="installed executable"):
        make_manifest(
            spec=_spec_with(
                mcp={
                    "servers": [
                        {
                            "name": "fs",
                            "transport": "stdio",
                            "command": ["sh", "-c", "mcp-server-filesystem /workspace"],
                        }
                    ]
                }
            )
        )


def test_stdio_mcp_server_accepts_executable():
    manifest = make_manifest(
        spec=_spec_with(
            mcp={
                "servers": [
                    {
                        "name": "filesystem",
                        "transport": "stdio",
                        "command": ["mcp-server-filesystem", "/workspace"],
                        "allowed_tools": ["read_file", "list_directory"],
                    }
                ]
            }
        )
    )

    server = manifest.spec.mcp.servers[0]
    assert server.allowed_tools == ("read_file", "list_directory")
    assert server.optional is False


def test_a_legacy_sse_server_is_rejected_with_the_replacement():
    """선언을 받아 두면 매니페스트는 통과하고 initialize 에서야 실패한다 — 연결 경로가 없다."""
    server = {"name": "legacy", "transport": "sse", "url": "https://mcp.example.com/sse"}

    with pytest.raises(ValidationError, match="use 'streamable-http'"):
        make_manifest(spec=_spec_with(mcp={"servers": [server]}))


def test_http_mcp_server_requires_exactly_one_of_sidecar_or_url():
    with pytest.raises(ValidationError, match="exactly one"):
        make_manifest(
            spec=_spec_with(mcp={"servers": [{"name": "browser", "transport": "streamable-http"}]})
        )


def test_a_remote_mcp_credential_must_not_reach_a_stdio_server():
    """프록시가 켜지면 원격 자격은 env 에서 빠진다 — 같은 이름의 stdio 서버는 뜨지 못한다."""
    from pydantic import ValidationError

    from aaestro.core.manifest import McpSpec

    remote = {
        "name": "corp",
        "transport": "streamable-http",
        "url": "https://mcp.example/mcp",
        "auth": {"type": "bearer", "token_env": "CORP_TOKEN"},
    }
    local = {"name": "fs", "transport": "stdio", "command": ["mcp-fs"], "env_allowlist": ["X"]}

    McpSpec(servers=(remote, local))
    with pytest.raises(ValidationError, match="CORP_TOKEN"):
        McpSpec(servers=(remote, {**local, "env_allowlist": ["X", "CORP_TOKEN"]}))


def test_http_mcp_server_rejects_both_sidecar_and_url():
    with pytest.raises(ValidationError, match="exactly one"):
        make_manifest(
            spec=_spec_with(
                mcp={
                    "servers": [
                        {
                            "name": "browser",
                            "transport": "streamable-http",
                            "sidecar": {"image": "mcp/playwright:1.2.0"},
                            "url": "https://example.com/mcp",
                        }
                    ]
                }
            )
        )


def test_sidecar_image_must_be_pinned():
    with pytest.raises(ValidationError, match="pinned"):
        make_manifest(
            spec=_spec_with(
                mcp={
                    "servers": [
                        {
                            "name": "browser",
                            "transport": "streamable-http",
                            "sidecar": {"image": "mcp/playwright:latest"},
                        }
                    ]
                }
            )
        )


def test_external_mcp_server_auth_env_must_be_allowlisted():
    with pytest.raises(ValidationError, match="env_allowlist"):
        make_manifest(
            spec=_spec_with(
                mcp={
                    "servers": [
                        {
                            "name": "corp-search",
                            "transport": "streamable-http",
                            "url": "https://mcp.internal.example.com/search",
                            "auth": {"type": "bearer", "token_env": "CORP_SEARCH_TOKEN"},
                        }
                    ]
                }
            )
        )


def test_external_mcp_server_auth_env_allowlisted_is_valid():
    manifest = make_manifest(
        spec=_spec_with(
            mcp={
                "servers": [
                    {
                        "name": "corp-search",
                        "transport": "streamable-http",
                        "url": "https://mcp.internal.example.com/search",
                        "auth": {"type": "bearer", "token_env": "CORP_SEARCH_TOKEN"},
                    }
                ]
            },
            runtime={"env_allowlist": ["CORP_SEARCH_TOKEN"]},
        )
    )

    assert manifest.spec.mcp.servers[0].auth is not None


def test_duplicate_mcp_server_names_are_rejected():
    with pytest.raises(ValidationError, match="duplicate mcp server name"):
        make_manifest(
            spec=_spec_with(
                mcp={
                    "servers": [
                        {"name": "fs", "transport": "stdio", "command": ["a"]},
                        {"name": "fs", "transport": "stdio", "command": ["b"]},
                    ]
                }
            )
        )


def test_mcp_env_allowlist_must_be_subset_of_runtime_allowlist():
    with pytest.raises(ValidationError, match="absent from"):
        make_manifest(
            spec=_spec_with(
                mcp={
                    "servers": [
                        {
                            "name": "fs",
                            "transport": "stdio",
                            "command": ["mcp-server-filesystem"],
                            "env_allowlist": ["SECRET_KEY"],
                        }
                    ]
                }
            )
        )


def test_agent_image_must_be_pinned():
    with pytest.raises(ValidationError, match="pinned"):
        make_manifest(spec=_spec_with(runtime={"image": "aaestro/agent-base:latest"}))


def test_duplicate_memory_alias_is_rejected():
    with pytest.raises(ValidationError, match="duplicate memory space alias"):
        make_manifest(
            spec=_spec_with(
                memory={
                    "spaces": [
                        {"ref": "memorysets/a@0.1.0", "as": "mem"},
                        {"ref": "memorysets/b@0.1.0", "as": "mem"},
                    ]
                }
            )
        )


@pytest.mark.parametrize(
    "path", ["/var/run/docker.sock", "/etc/passwd", "/root/.ssh", "/proc/self"]
)
def test_sensitive_volume_mounts_are_rejected(path):
    with pytest.raises(ValidationError, match="sensitive host path"):
        make_manifest(spec=_spec_with(runtime={"volumes": [{"name": "vol", "mount_path": path}]}))


@pytest.mark.parametrize(
    "path",
    [
        "//etc",
        "/var/../etc",
        "/./etc",
        "/etc/./passwd",
        "/proc/../sys",
        "/var/run/../run/docker.sock",
        "/etc/",
    ],
)
def test_sensitive_volume_mounts_are_rejected_after_normalization(path):
    with pytest.raises(ValidationError) as err:
        VolumeSpec(name="vol", mount_path=path)
    assert path not in str(err.value.errors()[0]["msg"])


@pytest.mark.parametrize("path", ["/etc\x00", "/data\n", "/da\tta", "/data\x7f"])
def test_volume_mount_path_rejects_control_characters(path):
    with pytest.raises(ValidationError) as err:
        VolumeSpec(name="vol", mount_path=path)
    assert "printable" in err.value.errors()[0]["msg"]
    assert path not in err.value.errors()[0]["msg"]


@pytest.mark.parametrize("path", ["etc", "data", "./data", "/..", "/a/../..", "/../etc"])
def test_volume_mount_path_must_be_absolute_and_stay_under_root(path):
    with pytest.raises(ValidationError):
        VolumeSpec(name="vol", mount_path=path)


@pytest.mark.parametrize(
    ("path", "stored"),
    [
        ("/data", "/data"),
        ("/workspace/x", "/workspace/x"),
        ("/etcetera", "/etcetera"),
        ("/rooted", "/rooted"),
        ("//data/./x/", "/data/x"),
        ("/a/../data", "/data"),
    ],
)
def test_volume_mount_path_is_stored_normalized(path, stored):
    assert VolumeSpec(name="vol", mount_path=path).mount_path == stored


@pytest.mark.parametrize(
    "name",
    [
        "/var/run/docker.sock",
        "/",
        "/etc",
        "./work",
        "../x",
        "a/b",
        "..",
        ".",
        "-v",
        "_v",
        "",
        "a b",
        "a" * 256,
        "v",
        "7",
        "work\n",
    ],
)
def test_volume_source_that_is_not_a_named_volume_is_rejected(name):
    with pytest.raises(ValidationError, match="docker named volume"):
        VolumeSpec(name=name, mount_path="/data")


@pytest.mark.parametrize("name", ["work", "cache-1", "a.b_c", "ab", "A" * 255])
def test_named_volume_is_accepted(name):
    assert VolumeSpec(name=name, mount_path="/data").name == name


def test_rejected_volume_source_is_not_echoed():
    with pytest.raises(ValidationError) as exc:
        VolumeSpec(name="/secret-host-dir", mount_path="/data")

    assert all("secret-host-dir" not in p["problem"] for p in field_problems(exc.value))


@pytest.mark.parametrize(
    ("volumes", "what"),
    [
        (
            [{"name": "work", "mount_path": "/a"}, {"name": "work", "mount_path": "/b"}],
            "name",
        ),
        (
            [{"name": "one", "mount_path": "/a"}, {"name": "two", "mount_path": "/a"}],
            "mount path",
        ),
        (
            [{"name": "one", "mount_path": "/data"}, {"name": "two", "mount_path": "/data/."}],
            "mount path",
        ),
    ],
)
def test_duplicate_volume_declarations_are_rejected(volumes, what):
    with pytest.raises(ValidationError, match=f"duplicate volume {what} at index"):
        make_manifest(spec=_spec_with(runtime={"volumes": volumes}))


def test_distinct_volumes_are_accepted():
    manifest = make_manifest(
        spec=_spec_with(
            runtime={
                "volumes": [
                    {"name": "one", "mount_path": "/a"},
                    {"name": "two", "mount_path": "/b"},
                ]
            }
        )
    )

    assert len(manifest.spec.runtime.volumes) == 2


def test_duplicate_volume_is_val_002_without_echoing_values(tmp_path):
    path = tmp_path / "manifest.yaml"
    vols = [
        {"name": "secretvol", "mount_path": "/secret-a"},
        {"name": "secretvol", "mount_path": "/secret-b"},
    ]
    path.write_text(yaml.safe_dump(manifest_dict(spec={"runtime": {"volumes": vols}})))

    with pytest.raises(AaestroError) as exc:
        parse_declaration(path, AgentManifest)

    assert exc.value.code == "VAL_002"
    assert "secretvol" not in repr(exc.value.payload())
    assert "secretvol" not in str(exc.value)


def _manifest_with_volume(agent: str, volume: str):
    return make_manifest(
        metadata={"name": agent},
        spec={"runtime": {"volumes": [{"name": volume, "mount_path": "/data"}]}},
    )


def test_volume_name_fitting_after_the_agent_prefix_is_accepted():
    """접두사를 붙여 정확히 255자인 이름은 통과한다 — 상한 검증이 정상 길이를 거절하지 않는다."""
    agent = "a"
    volume = "v" * (MAX_VOLUME_NAME_LENGTH - len(agent_volume_name(agent, "")))

    manifest = _manifest_with_volume(agent, volume)

    assert len(agent_volume_name(agent, volume)) == MAX_VOLUME_NAME_LENGTH
    assert manifest.spec.runtime.volumes[0].name == volume


def test_volume_name_too_long_after_the_agent_prefix_is_rejected_without_echo():
    agent = "a"
    volume = "secret" + "v" * (MAX_VOLUME_NAME_LENGTH - len(agent_volume_name(agent, "")) - 5)

    with pytest.raises(ValidationError) as exc:
        _manifest_with_volume(agent, volume)

    problems = field_problems(exc.value)
    assert any("prefixed with the agent name" in p["problem"] for p in problems)
    assert all("secret" not in p["problem"] for p in problems)


def test_volume_name_too_long_is_val_002_at_deploy_validation(tmp_path):
    """배포 검증의 선언 파일 경로 (`parse_declaration`) 에서 VAL_002 — 이름은 싣지 않는다."""
    raw = manifest_dict(
        metadata={"name": "a"},
        spec={"runtime": {"volumes": [{"name": "secret" + "v" * 244, "mount_path": "/data"}]}},
    )
    # 단독으로는 VolumeSpec 상한 안 (250자), 접두사를 붙여야 넘는다 — 새 검증기를 지나는 경로
    assert len(raw["spec"]["runtime"]["volumes"][0]["name"]) <= MAX_VOLUME_NAME_LENGTH
    path = tmp_path / "manifest.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")

    with pytest.raises(AaestroError) as exc:
        parse_declaration(path, AgentManifest)

    assert exc.value.code == "VAL_002"
    assert "secret" not in str(exc.value) + str(exc.value.details)


@pytest.mark.parametrize("cpu", ["one", "1.0.0", "-1", ""])
def test_invalid_cpu_is_rejected(cpu):
    with pytest.raises(ValidationError):
        ResourceSpec(cpu=cpu)


@pytest.mark.parametrize("memory", ["1GB", "1024", "1.5Gi", ""])
def test_invalid_memory_is_rejected(memory):
    with pytest.raises(ValidationError):
        ResourceSpec(memory=memory)


def test_resource_conversions():
    spec = ResourceSpec(cpu="2.5", memory="2Gi")

    assert spec.cpu_cores == 2.5
    assert spec.memory_bytes == 2 * 1024**3


def test_wrong_kind_is_rejected():
    with pytest.raises(ValidationError):
        AgentManifest.model_validate(manifest_dict(kind="Graph"))


def test_wrong_api_version_is_rejected():
    with pytest.raises(ValidationError):
        AgentManifest.model_validate(manifest_dict(apiVersion="aaestro/v2"))


def _group_dict(**overrides):
    base = {
        "apiVersion": "aaestro/v1",
        "kind": "Group",
        "metadata": {"name": "research", "version": "0.1.0"},
        "spec": {
            "quotas": {"cpu": "8.0", "memory": "16Gi", "max_agents": 10},
            "secrets": ["SEARCH_API_KEY"],
        },
    }
    base.update(overrides)
    return base


def test_group_manifest_is_valid():
    group = GroupManifest.model_validate(_group_dict())

    assert group.name == "research"
    assert group.is_global is False
    assert group.spec.quotas.cpu_cores == 8.0
    assert group.spec.quotas.memory_bytes == 16 * 1024**3


def test_global_group_is_recognized():
    group = GroupManifest.model_validate(
        _group_dict(metadata={"name": "global", "version": "0.1.0"})
    )

    assert group.is_global is True


def test_group_definition_must_not_declare_membership():
    with pytest.raises(ValidationError):
        GroupManifest.model_validate(
            _group_dict(metadata={"name": "research", "version": "0.1.0", "group": "other"})
        )


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        ("skillsets/web-search@0.2.0", ("skillsets", "web-search", "0.2.0")),
        ("agents/planner@1.0.0", ("agents", "planner", "1.0.0")),
        ("memorysets/agent-longterm@0.2.0", ("memorysets", "agent-longterm", "0.2.0")),
    ],
)
def test_parse_module_ref_valid(ref, expected):
    parsed = ParsedModuleRef.parse(ref)

    assert (parsed.type, parsed.name, parsed.version) == expected
    assert str(parsed) == ref


@pytest.mark.parametrize(
    "ref",
    [
        "web-search",
        "skillsets/x@latest",
        "skillsets/@1.0.0",
        "skillsets/x@main",
        "unknown/x@1.0.0",
        "skillsets/X@1.0.0",
        "skillsets/x@1.0.0\n",  # ``$`` 는 끝의 개행 앞에서도 맞는다 (#408)
    ],
)
def test_parse_module_ref_invalid(ref):
    with pytest.raises(ValueError, match="invalid module ref"):
        ParsedModuleRef.parse(ref)


@pytest.mark.parametrize(
    "image",
    [
        "registry.local:5000/mcp/foo",  # 레지스트리 포트를 태그로 오인하면 통과해버린다
        "mcp/foo",
        "mcp/foo:latest",
        "registry.local:5000/mcp/foo:latest",
    ],
)
def test_unpinned_sidecar_images_are_rejected(image):
    with pytest.raises(ValidationError, match="pinned"):
        McpSidecar(image=image)


@pytest.mark.parametrize(
    "image",
    [
        "mcp/playwright:1.2.0",
        "registry.local:5000/mcp/foo:1.2.0",
        "mcp/foo@sha256:" + "a" * 64,  # digest 고정도 유효한 pinning
    ],
)
def test_pinned_sidecar_images_are_accepted(image):
    assert McpSidecar(image=image).image == image


def test_sidecar_url_puts_the_declared_port_and_path_on_the_host():
    server = McpServerSpec(
        name="browser",
        transport="streamable-http",
        sidecar={"image": "mcp/playwright:1.2.0", "port": 3000, "path": "/rpc"},
    )

    assert sidecar_url("aaestro-0123456789abcdef0123", server) == (
        "http://aaestro-0123456789abcdef0123:3000/rpc"
    )


def test_sidecar_url_defaults_to_port_8000_and_mcp_path():
    server = McpServerSpec(
        name="browser", transport="streamable-http", sidecar={"image": "mcp/playwright:1.2.0"}
    )

    assert sidecar_url("aaestro-sidecar", server) == "http://aaestro-sidecar:8000/mcp"


def test_sidecar_names_never_collide_with_replicas_or_other_agents():
    # 에이전트 이름에 하이픈 연속이 없으므로 `--` 가 두 이름을 가른다
    assert sidecar_host("dep-1", "foo", "bar-0") != "aaestro-dep-1-foo-mcp-bar-0"
    assert sidecar_host("dep-1", "foo", "mcp-bar") != sidecar_host("dep-1", "foo-mcp", "bar")
    # 배포가 다르면 같은 에이전트의 사이드카도 다른 이름이다 (#476)
    assert sidecar_host("dep-1", "foo", "bar") != sidecar_host("dep-2", "foo", "bar")


def test_sidecar_host_without_a_deployment_is_the_pre_476_name():
    server = McpServerSpec(
        name="browser", transport="streamable-http", sidecar={"image": "mcp/playwright:1.2.0"}
    )

    assert sidecar_host(None, "researcher", "browser") == "aaestro-researcher--mcp-browser"
    assert sidecar_url(sidecar_host(None, "researcher", "browser"), server) == (
        "http://aaestro-researcher--mcp-browser:8000/mcp"
    )


def test_sidecar_url_refuses_a_non_sidecar_server():
    server = McpServerSpec(name="fs", transport="stdio", command=("mcp-server-filesystem",))

    with pytest.raises(ValueError, match="not a sidecar"):
        sidecar_url("aaestro-sidecar", server)


@pytest.mark.parametrize(
    "path", ["mcp", "/mcp?x=1", "/mcp#f", "//evil.example/mcp", "/a@b", "/a\\b", "/a b"]
)
def test_sidecar_path_cannot_rewrite_the_address(path):
    with pytest.raises(ValidationError, match="sidecar path"):
        McpSidecar(image="mcp/playwright:1.2.0", path=path)


@pytest.mark.parametrize("port", [0, 65536, -1])
def test_sidecar_port_must_be_a_real_port(port):
    with pytest.raises(ValidationError):
        McpSidecar(image="mcp/playwright:1.2.0", port=port)


def test_unpinned_agent_image_with_registry_port_is_rejected():
    with pytest.raises(ValidationError, match="pinned"):
        make_manifest(spec=_spec_with(runtime={"image": "registry.local:5000/aaestro/agent"}))


def test_digest_pinned_agent_image_is_accepted():
    image = "aaestro/agent-base@sha256:" + "b" * 64

    manifest = make_manifest(spec=_spec_with(runtime={"image": image}))

    assert manifest.spec.runtime.image == image


@pytest.mark.parametrize(
    "command",
    [
        ["/usr/bin/bash", "-c", "x"],
        ["/bin/zsh", "-c", "x"],
        ["/usr/bin/env", "mcp-server"],
        ["dash", "-c", "x"],
        ["fish", "-c", "x"],
    ],
)
def test_shell_commands_are_rejected_by_basename(command):
    """경로를 붙여도 셸은 셸이다 — basename 으로 판정해야 우회되지 않는다."""
    with pytest.raises(ValidationError, match="installed executable"):
        make_manifest(
            spec=_spec_with(
                mcp={"servers": [{"name": "fs", "transport": "stdio", "command": command}]}
            )
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [("cpu", "not-a-number"), ("cpu", "1.0.0"), ("memory", "1GB"), ("memory", "1024")],
)
def test_invalid_group_quota_is_rejected_at_schema_time(field, value):
    """quota 오타는 집계 시점이 아니라 배포 검증에서 잡혀야 한다."""
    with pytest.raises(ValidationError):
        GroupQuotas(**{field: value})


def test_valid_group_quota_is_accepted():
    quota = GroupQuotas(cpu="8.0", memory="16Gi", max_agents=10)

    assert quota.cpu_cores == 8.0
    assert quota.memory_bytes == 16 * 1024**3


def test_empty_group_quota_has_no_limits():
    quota = GroupQuotas()

    assert quota.cpu_cores is None
    assert quota.memory_bytes is None


def test_builder_merges_nested_overrides_recursively():
    """override 는 필요한 필드만 바꾸고 나머지 기본값을 보존해야 한다."""
    raw = manifest_dict(spec={"model": {"name": "claude-opus-5"}})

    assert raw["spec"]["model"]["name"] == "claude-opus-5"
    assert raw["spec"]["model"]["provider"] == "anthropic"  # 기존 기본값 유지
    assert raw["spec"]["promptset"]["ref"] == "promptsets/test@0.1.0"


def test_builder_replaces_non_mapping_values():
    raw = manifest_dict(spec={"skillsets": [{"ref": "skillsets/x@0.1.0"}]})

    assert raw["spec"]["skillsets"] == [{"ref": "skillsets/x@0.1.0"}]


# --- 이그레스 목적지 (#293) ------------------------------------------------------------


@pytest.mark.parametrize(
    "destination", ["api.example.com", "fake-provider:8000", "localhost", "a-b.c-d.example.com:443"]
)
def test_an_explicit_egress_destination_is_accepted(destination):
    from aaestro.core.manifest import RuntimeSpec

    assert RuntimeSpec(egress=(destination,)).egress == (destination,)


@pytest.mark.parametrize(
    "destination",
    [
        "*.example.com",
        "*",
        "https://api.example.com",
        "api.example.com/path",
        "API.example.com",
        "",
        "host:",
    ],
)
def test_a_vague_egress_destination_is_refused(destination):
    """와일드카드·스킴·경로를 받으면 선언이 "어디든" 이 된다."""
    from pydantic import ValidationError

    from aaestro.core.manifest import RuntimeSpec

    with pytest.raises(ValidationError):
        RuntimeSpec(egress=(destination,))


@pytest.mark.parametrize("destination", ["secret" * 11, "secret." * 80 + "com"])
def test_an_egress_destination_connect_never_accepts_is_refused_without_its_value(destination):
    """63자를 넘는 레이블 · 너무 긴 대상 — 조용히 빠지는 선언이 되지 않게 (#1312)."""
    from pydantic import ValidationError

    from aaestro.core.manifest import RuntimeSpec

    with pytest.raises(ValidationError) as caught:
        RuntimeSpec(egress=("api.example.com", destination))

    problems = str(field_problems(caught.value))
    assert "egress" in problems and "secret" not in problems


@pytest.mark.parametrize(
    "destination", ["api.example.com:0", "api.example.com:65536", "api.example.com:99999"]
)
def test_an_egress_port_outside_the_valid_range_is_refused(destination):
    """범위 밖 포트는 어떤 CONNECT 와도 맞지 않는다 — 선언이 조용히 쓸모없어진다 (#294 리뷰)."""
    from pydantic import ValidationError

    from aaestro.core.manifest import RuntimeSpec

    with pytest.raises(ValidationError):
        RuntimeSpec(egress=(destination,))


@pytest.mark.parametrize(
    "url",
    [
        "https://mcp.example:99999/mcp",
        "ftp://mcp.example/mcp",
        "mcp.example/mcp",
        "https://:443/mcp",
        "https://user:secret@mcp.example/mcp",
        "https://token@mcp.example/mcp",
    ],
)
def test_an_external_mcp_url_must_be_a_valid_http_url(url):
    """판정이 선언을 풀다 터지면 그 에이전트의 판정 전체가 멈춘다 (#294 리뷰)."""
    from pydantic import ValidationError

    from aaestro.core.manifest import McpServerSpec

    with pytest.raises(ValidationError):
        McpServerSpec(name="corp", transport="streamable-http", url=url)


@pytest.mark.parametrize(
    "char",
    [" ", "\t", "\n", "\r", "\x00", "\x7f", "\xa0", "\xad", "\u200b", "\u2028", "\u202e", "\u3000"],
)
@pytest.mark.parametrize(
    "where", ["{}https://mcp.example/s", "https://m{}cp.example/s", "https://mcp.example/s{}"]
)
def test_an_external_mcp_url_refuses_whitespace_and_control_characters(where, char):
    """파서가 탭 · 개행을 조용히 지워 적힌 호스트와 연결하는 호스트가 달라진다 (#1303)."""
    from pydantic import ValidationError

    from aaestro.core.errors import field_problems
    from aaestro.core.manifest import McpServerSpec

    with pytest.raises(ValidationError) as caught:
        McpServerSpec(name="corp", transport="streamable-http", url=where.format(char))

    assert "example" not in str(field_problems(caught.value))


def test_a_percent_encoded_or_non_ascii_mcp_url_is_still_accepted():
    from aaestro.core.manifest import McpServerSpec

    for url in ("https://mcp.example/a%20b", "https://한글.example/경로"):
        assert McpServerSpec(name="corp", transport="streamable-http", url=url).url == url


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        ("agents/planner@0.1.0", ("planner", "0.1.0")),
        ("agents/feed-watcher@1.2.3", ("feed-watcher", "1.2.3")),
        # 형식이 틀려도 던지지 않는다 — 배포 검증이 "없는 에이전트" 로 보고한다
        ("agents/planner", ("planner", "")),
    ],
)
def test_an_agent_ref_splits_into_name_and_version(ref, expected):
    """노드가 가리키는 에이전트를 찾는 규칙은 이 하나뿐이다 (#319)."""
    from aaestro.core.manifest import agent_name, agent_ref_parts

    assert agent_ref_parts(ref) == expected
    assert agent_name(ref) == expected[0]


# --- 모델 회복력 선언 (#358) ---------------------------------------------------

PRIMARY = {"provider": "anthropic", "name": "claude-sonnet-5"}
HAIKU = {"provider": "anthropic", "name": "claude-haiku-4-5", "on": ["rate_limit"]}


def test_a_model_without_resilience_keys_keeps_its_old_shape():
    model = make_manifest().spec.model

    assert (model.fallbacks, model.retry, model.circuit) == ((), None, None)
    assert model.providers() == frozenset({"anthropic"})


def test_a_full_resilience_declaration_loads():
    model = ModelConfig.model_validate(
        {
            **PRIMARY,
            "fallbacks": [HAIKU],
            "retry": {"rate_limit": {"start_s": 10, "attempts": 5}},
            "circuit": {"max_failures": 5, "reset_s": 60},
        }
    )

    assert model.fallbacks[0].on == ("rate_limit",)
    assert model.retry is not None and model.retry.rate_limit is not None
    assert model.circuit is not None and model.circuit.reset_s == 60


@pytest.mark.parametrize(
    "extra",
    [
        {"fallbacks": [{**PRIMARY, "on": ["rate_limit"]}]},  # 주 모델과 같다
        {"fallbacks": [HAIKU, HAIKU]},  # fallback 중복
        {"fallbacks": [{**HAIKU, "on": []}]},  # 빈 on
        {"fallbacks": [{**HAIKU, "on": ["rate_limit", "rate_limit"]}]},
        {"fallbacks": [{**HAIKU, "on": ["timeout"]}]},  # 모르는 trigger
        {"retry": {"network": {"start_s": 5, "attempts": 3, "max_s": 1}}},
        {"retry": {"network": {"start_s": 1, "attempts": 0}}},
        {"circuit": {"max_failures": 0, "reset_s": 60}},
        {"fallback": [HAIKU]},  # 오타 — 조용히 무시되면 백업이 없는 채로 돈다
    ],
)
def test_an_invalid_resilience_declaration_is_rejected(extra):
    with pytest.raises(ValidationError):
        ModelConfig.model_validate({**PRIMARY, **extra})


@pytest.mark.parametrize("model_cls", [ModelConfig, ModelOverride])
@pytest.mark.parametrize("value", [0, -1])
def test_a_non_positive_max_tokens_is_rejected(model_cls, value):
    with pytest.raises(ValidationError):
        model_cls.model_validate({**PRIMARY, "max_tokens": value})


@pytest.mark.parametrize("model_cls", [ModelConfig, ModelOverride])
def test_a_positive_max_tokens_is_accepted(model_cls):
    assert model_cls.model_validate({**PRIMARY, "max_tokens": 1}).max_tokens == 1


def test_overrides_apply_nearest_last():
    """manifest → 노드 → 배포 — 가까운 쪽이 이긴다."""
    base = ModelConfig.model_validate({**PRIMARY, "max_tokens": 100, "fallbacks": [HAIKU]})
    node = ModelOverride.model_validate({"name": "claude-opus-5", "max_tokens": 200})
    deploy = ModelOverride.model_validate({"max_tokens": 300})

    resolved = base.overridden(node, None, deploy)

    assert (resolved.provider, resolved.name, resolved.max_tokens) == (
        "anthropic",
        "claude-opus-5",
        300,
    )
    assert resolved.fallbacks == base.fallbacks  # 명시하지 않은 키는 아래 계층을 지킨다


def test_an_explicit_empty_override_clears_the_lower_layer():
    base = ModelConfig.model_validate(
        {**PRIMARY, "fallbacks": [HAIKU], "circuit": {"max_failures": 5, "reset_s": 60}}
    )

    resolved = base.overridden(ModelOverride.model_validate({"fallbacks": [], "circuit": None}))

    assert (resolved.fallbacks, resolved.circuit) == ((), None)


def test_null_fallbacks_override_clears_the_lower_layer():
    base = ModelConfig.model_validate({**PRIMARY, "fallbacks": [HAIKU]})

    assert base.overridden(ModelOverride.model_validate({"fallbacks": None})).fallbacks == ()


def test_an_override_that_collides_with_a_fallback_is_rejected_after_resolution():
    base = ModelConfig.model_validate({**PRIMARY, "fallbacks": [HAIKU]})

    with pytest.raises(ValidationError):
        base.overridden(ModelOverride.model_validate({"name": "claude-haiku-4-5"}))


@pytest.mark.parametrize(
    "override",
    [{"provider": "anthropic"}, {"provider": None, "name": "x"}, {"name": None}, {"temp": 1}],
)
def test_an_invalid_override_is_rejected(override):
    with pytest.raises(ValidationError):
        ModelOverride.model_validate(override)


def test_merged_lets_the_later_override_win_only_where_it_speaks():
    node = ModelOverride.model_validate({"name": "claude-opus-5", "max_tokens": 200})
    deploy = ModelOverride.model_validate({"max_tokens": 300})

    merged = node.merged(deploy)

    assert (merged.name, merged.max_tokens) == ("claude-opus-5", 300)
    assert merged.model_fields_set == {"name", "max_tokens"}


# --- 끝 개행 거절 (#622) — `$` 는 끝 개행 앞에서도 맞으므로 전체 일치로 검사한다 -----


def test_group_with_trailing_newline_is_rejected():
    with pytest.raises(ValidationError):
        AgentManifest.model_validate(manifest_dict(metadata={"group": "research\n"}))


def test_mcp_server_name_with_trailing_newline_is_rejected():
    with pytest.raises(ValidationError):
        McpServerSpec(name="fs\n", transport="stdio", command=("x",))


@pytest.mark.parametrize(
    "kwargs",
    [{"cpu": "1.0\n"}, {"memory": "1Gi\n"}],
)
def test_resource_spec_with_trailing_newline_is_rejected(kwargs):
    with pytest.raises(ValidationError):
        ResourceSpec(**kwargs)


@pytest.mark.parametrize(
    "kwargs",
    [{"cpu": "8.0\n"}, {"memory": "16Gi\n"}],
)
def test_group_quotas_with_trailing_newline_is_rejected(kwargs):
    with pytest.raises(ValidationError):
        GroupQuotas(**kwargs)


def test_artifact_quota_with_trailing_newline_is_rejected():
    from aaestro.core.manifest import ArtifactSpec

    with pytest.raises(ValidationError):
        ArtifactSpec(quota="50Gi\n")


@pytest.mark.parametrize("alias", ["notes\n", "a b", "a:b", "a*", "", " ", "\t"])
def test_memory_space_alias_must_be_a_readable_space_id_piece(alias):
    # 별칭으로 만든 space id 를 판정 지점이 거절하면 선언만 받고 접근이 조용히 막힌다
    with pytest.raises(ValidationError):
        MemorySpaceRef.model_validate({"ref": "memorysets/a@1.0.0", "as": alias})


def test_memory_space_alias_error_does_not_carry_the_value():
    with pytest.raises(ValidationError) as exc_info:
        MemorySpaceRef.model_validate({"ref": "memorysets/a@1.0.0", "as": "secret value"})

    assert "secret value" not in str(exc_info.value.errors()[0]["msg"])


def test_memory_alias_accepts_what_the_decision_point_reads():
    from aaestro.access.baselines import SPACE_ID

    ref = MemorySpaceRef.model_validate({"ref": "memorysets/a@1.0.0", "as": "long-term_1.x"})

    assert SPACE_ID.fullmatch(f"local:worker:{ref.alias}") is not None


@pytest.mark.parametrize(
    ("model", "payload"),
    [
        (Metadata, {"name": "agent\n", "version": "0.1.0"}),
        (Metadata, {"name": "agent", "version": "0.1.0\n"}),
        (ModuleRef, {"ref": "skillsets/a@1.0.0\n"}),
        (MemorySpaceRef, {"ref": "memorysets/a@1.0.0\n", "as": "notes"}),
        (MemorySpaceRef, {"ref": "memorysets/a@1.0.0", "as": "notes", "writers": ["w\n"]}),
        (CeilingMemory, {"space": "local:worker:notes\n"}),
    ],
)
def test_pattern_validated_fields_reject_a_trailing_newline(model, payload):
    with pytest.raises(ValidationError):
        model.model_validate(payload)


HUGE_CPU = "9" * 400  # float() 가 inf 로 바꾸는 값 — 한도가 사라진다 (#646)
HUGE_MEMORY = "9" * 400 + "Gi"


def test_resource_notations_that_turn_infinite_or_absurd_are_rejected_everywhere():
    """공용 검증 한 곳 — ResourceSpec · GroupQuotas · ArtifactSpec · host_limits 가 같은 답이다."""
    from aaestro.config import HostLimits
    from aaestro.core.manifest import ArtifactSpec, GroupQuotas, ResourceSpec

    for build in (
        lambda: ResourceSpec(cpu=HUGE_CPU),
        lambda: ResourceSpec(memory=HUGE_MEMORY),
        lambda: GroupQuotas(cpu=HUGE_CPU),
        lambda: GroupQuotas(memory=HUGE_MEMORY),
        lambda: ArtifactSpec(quota=HUGE_MEMORY),
        lambda: HostLimits(cpu=HUGE_CPU),
        lambda: HostLimits(memory=HUGE_MEMORY),
    ):
        with pytest.raises(ValidationError) as excinfo:
            build()
        assert "999" not in str(excinfo.value.errors()[0]["msg"]), "거절 사유에 값이 실렸다"
    # 경계: 상한 안의 값은 그대로 받는다
    assert ResourceSpec(cpu="64", memory="1024Ti").memory_bytes == 1024**4 * 1024


def test_declaring_push_notifications_is_val_002(tmp_path):
    """A2A 서버는 push 설정을 전부 거절한다 — 선언을 조용히 무시하면 켜진 줄 안다 (#420)."""
    raw = manifest_dict(
        spec={"a2a": {"enabled": True, "capabilities": {"push_notifications": True}}}
    )
    path = tmp_path / "manifest.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")

    with pytest.raises(AaestroError) as exc:
        parse_declaration(path, AgentManifest)

    assert exc.value.code == "VAL_002"
    assert "push notifications are not supported" in str(exc.value.details)


def test_push_notifications_false_is_still_accepted():
    """옛 선언 (``false`` 를 명시) 은 그대로 받는다."""
    manifest = AgentManifest.model_validate(
        manifest_dict(
            spec={"a2a": {"enabled": True, "capabilities": {"push_notifications": False}}}
        )
    )

    assert manifest.spec.a2a.capabilities.push_notifications is False


# --- runtime 이 거는 artifact 볼륨 이름의 상한 (#719) ---------------------------------


def test_artifact_volume_names_fitting_the_limit_are_accepted():
    agent = "a" * (MAX_VOLUME_NAME_LENGTH - len(agent_volume_name("", "artifacts")))
    group = "g" * (MAX_VOLUME_NAME_LENGTH - len(group_artifact_volume_name("")))

    manifest = make_manifest(metadata={"name": agent, "group": group})

    assert len(agent_volume_name(manifest.name, "artifacts")) == MAX_VOLUME_NAME_LENGTH
    assert len(group_artifact_volume_name(group)) == MAX_VOLUME_NAME_LENGTH


@pytest.mark.parametrize(
    ("agent", "group", "field"),
    [
        ("a" * (MAX_VOLUME_NAME_LENGTH - len(agent_volume_name("", "artifacts")) + 1), None,
         "metadata.name"),
        ("a", "g" * (MAX_VOLUME_NAME_LENGTH - len(group_artifact_volume_name("")) + 1),
         "metadata.group"),
    ],
)  # fmt: skip
def test_artifact_volume_name_too_long_is_val_002_at_deploy_validation(
    tmp_path, agent, group, field
):
    """Docker 가 거절하기 전에 배포 검증이 거절한다 — 이름은 싣지 않는다."""
    metadata = {"name": agent, **({"group": group} if group else {})}
    path = tmp_path / "manifest.yaml"
    path.write_text(yaml.safe_dump(manifest_dict(metadata=metadata)))

    with pytest.raises(AaestroError) as exc:
        parse_declaration(path, AgentManifest)

    assert exc.value.code == "VAL_002"
    assert field in repr(exc.value.payload()) or field in str(exc.value)
    assert (group or agent) not in repr(exc.value.payload())


# --- artifact 스코프 이름이 겹치는 선언 (#719) ----------------------------------------


@pytest.mark.parametrize(
    ("name", "group"), [("research", "research"), ("global", None), ("global", "research")]
)
def test_an_agent_named_like_its_group_or_global_is_val_002(tmp_path, name, group):
    """참조 `artifact://<이름>/…` 가 스코프를 가리지 못한다 — 위치만 말하고 값은 싣지 않는다."""
    metadata = {"name": name, **({"group": group} if group else {})}
    path = tmp_path / "manifest.yaml"
    path.write_text(yaml.safe_dump(manifest_dict(metadata=metadata)))

    with pytest.raises(AaestroError) as exc:
        parse_declaration(path, AgentManifest)

    assert exc.value.code == "VAL_002"
    assert "metadata.name" in str(exc.value.payload())


def test_distinct_agent_group_and_scope_names_are_accepted():
    manifest = make_manifest(metadata={"name": "worker", "group": "research"})

    assert (manifest.name, manifest.metadata.group) == ("worker", "research")


@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan")])
@pytest.mark.parametrize(
    "extra",
    [
        lambda v: {"retry": {"network": {"start_s": v, "attempts": 1}}},
        lambda v: {"retry": {"network": {"start_s": 1, "attempts": 1, "max_s": v}}},
        lambda v: {"circuit": {"max_failures": 1, "reset_s": v}},
    ],
)
def test_non_finite_resilience_times_are_rejected(extra, value):
    with pytest.raises(ValidationError) as exc_info:
        ModelConfig.model_validate({**PRIMARY, **extra(value)})

    assert {e["type"] for e in exc_info.value.errors()} == {"finite_number"}


# --- 구독 직결 (#1099) ---------------------------------------------------------------

SUBSCRIPTION = {**PRIMARY, "credential": "subscription"}


def subscription_manifest(**spec):
    return manifest_dict(spec={"model": SUBSCRIPTION, "entrypoint": "agent:Custom", **spec})


def test_the_model_credential_defaults_to_the_proxy():
    assert ModelConfig.model_validate(PRIMARY).credential == "proxy"


def test_a_subscription_custom_agent_is_accepted():
    manifest = AgentManifest.model_validate(subscription_manifest())

    assert manifest.spec.model.credential == "subscription"


@pytest.mark.parametrize(
    "model",
    [
        {"provider": "openai-compat", "name": "gpt-5", "credential": "subscription"},
        {**SUBSCRIPTION, "fallbacks": [HAIKU]},
        {**PRIMARY, "credential": "operator"},
    ],
)
def test_an_invalid_subscription_model_is_rejected(model):
    with pytest.raises(ValidationError):
        ModelConfig.model_validate(model)


def test_a_subscription_without_an_entrypoint_is_rejected():
    """기본 루프는 Messages API 키로 부른다 — 구독 토큰을 쓰지 못한다."""
    doc = manifest_dict(spec={"model": SUBSCRIPTION})

    with pytest.raises(ValidationError, match="requires spec.entrypoint"):
        AgentManifest.model_validate(doc)


def test_an_override_cannot_change_the_credential():
    with pytest.raises(ValidationError):
        ModelOverride.model_validate({"credential": "proxy"})


@pytest.mark.parametrize(
    "override",
    [{"provider": "openai-compat", "name": "gpt-5"}, {"fallbacks": [HAIKU]}],
)
def test_an_override_cannot_move_a_subscription_off_its_single_anthropic_model(override):
    base = ModelConfig.model_validate(SUBSCRIPTION)

    with pytest.raises(ValidationError):
        base.overridden(ModelOverride.model_validate(override))


# --- display_name (#1132) -------------------------------------------------------

DISPLAY_NAME_ACCEPTED = [
    "a",
    "x" * 64,
    "리서처",
    "Café Writer",
    "プランナー",
    "\u304b\u309a",  # NFC 로 합쳐지지 않는 반탁점 — 글자 뒤 결합 표시
    "planner-v2_beta.1",
]
DISPLAY_NAME_REJECTED = [
    "",
    "x" * 65,
    " lead",
    "trail ",
    "[aaestro]",
    "a[b",  # 여는 · 닫는 기호를 하나씩 — 다른 글자가 대신 거절하지 않게
    "a]b",
    "(x)",
    "a)b",
    "<x>",
    "a>b",
    "a;b",
    "a:b",
    "a\nb",
    "a\tb",
    "a\u200bb",  # 폭 없는 공백 (Cf)
    "a\u202eb",  # bidi 제어 (Cf)
    "\uff1cx\uff1e",  # 전각 꺾쇠
    "robot \U0001f916",  # 이모지
    "a\u3000b",  # 다른 공백
    "\u0301",  # 결합 표시만
    "e\u0301",  # NFC 가 아니다 — é 로 합쳐진다
    "a\u20e3",  # 둘러싸는 결합 표시 (Me)
    "\u3164",  # 한글 채움 문자 하나 — 빈 것처럼 보이는 이름 (Lo)
    "가\u3164",
    "a\ufe0f",  # 변형 선택자 (Mn)
    "a\u034f",  # 결합 자소 결합자 (Mn)
    "a\U000e0100",  # 변형 선택자 보충 (Mn)
    "a\u180b",  # 몽골 자유 변형 선택자 (Mn)
    "\u115f",  # 한글 초성 채움 (Lo)
    "\uffa0",  # 반각 한글 채움 (Lo)
]


def _metadata(display_name: object) -> dict:
    return {"name": "solo", "version": "0.1.0", "display_name": display_name}


@pytest.mark.parametrize("value", DISPLAY_NAME_ACCEPTED)
def test_display_name_valid_value_is_kept(value):
    from aaestro.core.topology import GraphMetadata

    assert AgentMetadata.model_validate(_metadata(value)).display_name == value
    assert GraphMetadata.model_validate(_metadata(value)).display_name == value


@pytest.mark.parametrize("value", [*DISPLAY_NAME_REJECTED, 7, ["a"], True])
def test_display_name_invalid_value_is_rejected_without_echo(value):
    from aaestro.core.topology import GraphMetadata

    for model in (AgentMetadata, GraphMetadata):
        with pytest.raises(ValidationError) as caught:
            model.model_validate(_metadata(value))
        problems = field_problems(caught.value)
        assert [p["field"] for p in problems] == ["display_name"]
        if isinstance(value, str) and len(value.strip()) > 1:
            assert all(value.strip() not in p["problem"] for p in problems)


def test_display_name_absent_defaults_to_none():
    assert AgentMetadata.model_validate({"name": "solo", "version": "0.1.0"}).display_name is None


def test_group_manifest_display_name_rejected_as_unknown_key():
    doc = _group_dict()
    doc["metadata"] = {**doc["metadata"], "display_name": "리서치"}

    with pytest.raises(ValidationError) as caught:
        GroupManifest.model_validate(doc)
    assert [p["field"] for p in field_problems(caught.value)] == ["metadata.display_name"]


@pytest.mark.parametrize("char", ["(", ")", "[", "]", "<", ">", "\n", "\r"])
def test_check_display_name_refuses_notation_and_line_characters(char):
    """#1134 — 표시 이름은 모델이 읽는 안내 줄에 ``표시 (키)`` 로 들어간다.

    괄호 · 대괄호 · 꺾쇠 · 개행을 받으면 다른 키나 프레임워크 표기를 흉내 낼 수 있다.
    """
    from aaestro.core.manifest import check_display_name

    for value in (char, f"a{char}b", f"Lead{char}"):
        with pytest.raises(ValueError):
            check_display_name(value)


def test_env_allowlist_refuses_the_peer_names_wiring_key():
    """#1134 — ``AAESTRO_A2A_PEER_NAMES`` 는 runtime 이 넣는다. allowlist 로 들일 수 없다."""
    with pytest.raises(ValidationError, match="env_allowlist"):
        make_manifest(spec=_spec_with(runtime={"env_allowlist": ["AAESTRO_A2A_PEER_NAMES"]}))


def test_env_allowlist_refuses_the_access_ask_timeout_wiring_key():
    """#1073 — 회귀: 이 키는 runtime 이 넣는다. ``AAESTRO_`` 접두사로 이미 거절된다 (원래 통과)."""
    with pytest.raises(ValidationError, match="env_allowlist"):
        make_manifest(spec=_spec_with(runtime={"env_allowlist": ["AAESTRO_ACCESS_ASK_TIMEOUT_S"]}))


# --- 해석 · 연결하는 호스트 이름 (#1249) ------------------------------------------------


@pytest.mark.parametrize(
    "host", ["x.inv\\097lid", "ev\\105l.example", "evi\\l.example", "ev＼105l.a", "ev﹨105l.a"]
)
def test_a_host_with_a_dns_escape_is_refused(host):
    """해석기는 IDNA 뒤에 ``\\DDD`` 를 한 번 더 푼다 — 다른 이름이 질의된다 (#1301)."""
    with pytest.raises(UnicodeError):
        ascii_host(host)
    with pytest.raises(UnicodeError):
        with_ascii_host(urlsplit(f"https://{host}/x"))


@pytest.mark.parametrize("host", [None, "", ".", "\u00ad", "a..b", "a" * 64, "a…b.example"])
def test_a_host_the_resolver_cannot_look_up_is_refused(host):
    """해석기는 None · 빈 이름에 루프백을 돌려준다 — ``…`` 은 바꾼 뒤에야 빈 레이블이 된다."""
    with pytest.raises(UnicodeError):
        ascii_host(host)


@pytest.mark.parametrize(
    ("url", "netloc"),
    [
        ("https://MCP.Example:443/x", "MCP.Example:443"),
        ("https://한글.example:8443/x", "xn--bj0bj06e.example:8443"),
        ("https://ｅvil.example:443/x", "evil.example:443"),
        ("https://[fe80::1%é]:8443/x", "[xn--fe80::1%-i1a]:8443"),
    ],
)
def test_only_a_non_ascii_netloc_is_rewritten(url, netloc):
    parts = with_ascii_host(urlsplit(url))

    assert parts.netloc == netloc and parts.path == "/x"
    assert parts.port in (443, 8443)


@pytest.mark.parametrize("host", ["a［］x", "a［evil.example", "［evil］.example"])
def test_a_host_that_reads_as_another_once_encoded_is_refused(host):
    """전각 대괄호는 ``[`` 가 되어 URL 의 호스트가 그 뒤만 (또는 None 이) 된다."""
    with pytest.raises(UnicodeError):
        with_ascii_host(urlsplit(f"https://{host}/x"))
