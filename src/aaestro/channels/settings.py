"""Channel gateway settings — environment only.

게이트웨이는 플랫폼 자격을 쥐는 경계 프로세스라 설정 파일을 읽지 않는다 (이그레스 프록시와 같은 결).
모르는 ``AAESTRO_CHANNEL_*`` 키는 오타일 수 있어 기동하지 않는다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from aaestro.config import REPO_ROOT_ENV, RegistryRoots
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.startup import refuse_unsendable_credential

if TYPE_CHECKING:
    from collections.abc import Mapping

CHANNEL_ENV_PREFIX = "AAESTRO_CHANNEL_"
CONTROL_URL_ENV = "AAESTRO_CHANNEL_CONTROL_URL"
TOKEN_ENV = "AAESTRO_CHANNEL_TOKEN"  # noqa: S105 — 키 이름이지 값이 아니다
STORE_ENV = "AAESTRO_CHANNEL_STORE"
TELEGRAM_API_BASE_ENV = "AAESTRO_CHANNEL_TELEGRAM_API_BASE"
"""선택 — 자체 호스팅 Bot API 서버 (e2e 에서는 대역) 를 가리킨다."""
REGISTRY_ROOT_ENV_PREFIX = "AAESTRO_REGISTRY_ROOT_"
"""이그레스 프록시와 같은 이름 — 배포가 같은 루트를 실어 준다.

``egress.__main__`` 은 import 하지 않는다 (경계 밖 패키지)."""
UI_URL_ENV = "AAESTRO_CHANNEL_UI_URL"
"""선택 — 승인 게이트 알림에 싣는 UI 첫 화면 주소 (run 딥링크는 없다)."""
KNOWN_CHANNEL_ENV = frozenset(
    {CONTROL_URL_ENV, TOKEN_ENV, STORE_ENV, TELEGRAM_API_BASE_ENV, UI_URL_ENV}
)


@dataclass(frozen=True)
class ChannelSettings:
    """Validated process settings. 토큰은 repr 에 나오지 않는다."""

    control_url: str
    token: str = field(repr=False)
    store_path: str
    repo_root: str
    registry_roots: dict[str, str]
    telegram_api_base: str | None = None
    ui_url: str | None = None


def channel_settings(environ: Mapping[str, str]) -> ChannelSettings:
    """Read the gateway settings from the environment.

    Raises:
        AaestroError: CONFIG/``CFG_001`` on a missing required setting, an unknown
            ``AAESTRO_CHANNEL_*`` key, a token no request header can carry, or a bad registry root —
            ``details`` holds key names only.
    """
    unknown = sorted(
        k for k in environ if k.startswith(CHANNEL_ENV_PREFIX) and k not in KNOWN_CHANNEL_ENV
    )
    if unknown:
        raise config_error("unknown channel gateway setting", unknown)
    required = (CONTROL_URL_ENV, TOKEN_ENV, STORE_ENV, REPO_ROOT_ENV)
    missing = [key for key in required if not environ.get(key, "").strip()]
    if missing:
        raise config_error("channel gateway setting is missing", missing)
    refuse_unsendable_credential(environ[TOKEN_ENV], [TOKEN_ENV])
    api_base = environ.get(TELEGRAM_API_BASE_ENV, "").strip() or None
    if api_base is not None and not _is_http_url(api_base):
        raise config_error("telegram api base must be an http(s) url", [TELEGRAM_API_BASE_ENV])
    ui_url = environ.get(UI_URL_ENV, "").strip() or None
    if ui_url is not None and not _is_http_url(ui_url):
        raise config_error("ui url must be an http(s) url", [UI_URL_ENV])
    return ChannelSettings(
        control_url=environ[CONTROL_URL_ENV].strip(),
        token=environ[TOKEN_ENV],
        store_path=environ[STORE_ENV].strip(),
        repo_root=environ[REPO_ROOT_ENV].strip(),
        registry_roots=_registry_roots(environ),
        telegram_api_base=api_base,
        ui_url=ui_url,
    )


def _is_http_url(value: str) -> bool:
    # 접두사만 보면 "http://" · 공백 든 값이 통과해 첫 호출에서야 NET_001 로 드러난다
    if any(ch.isspace() or not ch.isprintable() for ch in value):
        return False
    parts = urlsplit(value)
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def _registry_roots(environ: Mapping[str, str]) -> dict[str, str]:
    # egress.__main__._registry_roots 와 같은 규칙 — 그 모듈은 이 프로세스가 import 하지 않는다
    known = {name.upper(): name for name in RegistryRoots.model_fields}
    given = {k: v for k, v in environ.items() if k.startswith(REGISTRY_ROOT_ENV_PREFIX)}
    bad = sorted(
        k for k, v in given.items()
        if k[len(REGISTRY_ROOT_ENV_PREFIX):] not in known or not v.strip()
    )  # fmt: skip
    if bad:
        raise config_error("unknown or empty registry root setting", bad)
    return {known[k[len(REGISTRY_ROOT_ENV_PREFIX) :]]: v for k, v in given.items()}


def config_error(message: str, keys: list[str]) -> AaestroError:
    return AaestroError(
        category=ErrorCategory.CONFIG,
        code=ErrorCode.CFG_001,
        message=message,
        details={"settings": keys},
    )
