"""Authentication boundary for the shared workbench API."""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from hmac import compare_digest
from urllib.parse import urlsplit

from fastapi import HTTPException, Request

ROLES = ("admin", "reviewer", "analyst")
ASYMMETRIC_ALGORITHMS = frozenset({"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"})
WORKSPACE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,126}")
SUBJECT = re.compile(r"[!-~]{1,128}")


@dataclass(frozen=True, slots=True)
class Identity:
    user_id: str
    workspace_id: str
    role: str


@dataclass(frozen=True, slots=True)
class OIDCSettings:
    issuer: str
    audience: str
    jwks_url: str
    algorithms: tuple[str, ...] = ("RS256",)
    workspace_claim: str = "workspace_id"
    role_claim: str = "roles"
    role_map: dict[str, str] = field(default_factory=lambda: {role: role for role in ROLES})

    def __post_init__(self):
        for name, value in (("issuer", self.issuer), ("JWKS URL", self.jwks_url)):
            url = urlsplit(value)
            if url.scheme != "https" or not url.hostname or url.username or url.fragment or url.query:
                raise ValueError(f"OIDC {name} must be an HTTPS URL without credentials, query, or fragment")
        if not self.audience or not self.workspace_claim or not self.role_claim:
            raise ValueError("OIDC requires an audience and trusted workspace and role claims")
        if not self.algorithms or not set(self.algorithms) <= ASYMMETRIC_ALGORITHMS:
            raise ValueError("OIDC algorithms must be configured asymmetric signing algorithms")
        if not isinstance(self.role_map, dict) or not self.role_map or any(
            not isinstance(key, str) or not key.strip() or role not in ROLES
            for key, role in self.role_map.items()
        ):
            raise ValueError("OIDC role map must map exact claim values to analyst, reviewer, or admin")

    @classmethod
    def from_environment(cls, environment: Mapping[str, str]) -> "OIDCSettings | None":
        mode = environment.get("SHANGYU_AUTH_MODE", "demo").strip().lower()
        if mode == "demo":
            return None
        if mode != "oidc":
            raise ValueError("SHANGYU_AUTH_MODE must be demo or oidc")
        role_map = environment.get("SHANGYU_OIDC_ROLE_MAP")
        return cls(
            issuer=environment.get("SHANGYU_OIDC_ISSUER", ""),
            audience=environment.get("SHANGYU_OIDC_AUDIENCE", ""),
            jwks_url=environment.get("SHANGYU_OIDC_JWKS_URL", ""),
            algorithms=tuple(value.strip() for value in environment.get("SHANGYU_OIDC_ALGORITHMS", "RS256").split(",")),
            workspace_claim=environment.get("SHANGYU_OIDC_WORKSPACE_CLAIM", "workspace_id"),
            role_claim=environment.get("SHANGYU_OIDC_ROLE_CLAIM", "roles"),
            role_map=json.loads(role_map) if role_map else {role: role for role in ROLES},
        )


def claim(claims: Mapping, name: str):
    if name in claims:
        return claims[name]
    current = claims
    for key in name.split("."):
        if not isinstance(current, Mapping) or key not in current:
            return None
        current = current[key]
    return current


def oidc_identity_dependency(settings: OIDCSettings):
    import jwt
    from jwt.exceptions import PyJWKClientConnectionError, PyJWTError

    keys = jwt.PyJWKClient(settings.jwks_url, timeout=4, lifespan=300, cooldown_duration=5)
    role_map = dict(settings.role_map)

    def resolve_identity(request: Request) -> Identity:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        try:
            if scheme.lower() != "bearer" or not token or len(token) > 16_384:
                raise jwt.InvalidTokenError("Bearer access token required")
            header = jwt.get_unverified_header(token)
            token_type = header.get("typ")
            kid = header.get("kid")
            algorithm = header.get("alg")
            if (
                not isinstance(token_type, str) or token_type.lower() not in {"at+jwt", "application/at+jwt"}
                or not isinstance(kid, str) or not 1 <= len(kid) <= 128
                or algorithm not in settings.algorithms
            ):
                raise jwt.InvalidTokenError("Unexpected access token header")
            key = keys.get_signing_key(kid)
            if algorithm != key.algorithm_name:
                raise jwt.InvalidTokenError("Unexpected signing key algorithm")
            claims = jwt.decode(
                token, key=key, algorithms=settings.algorithms, issuer=settings.issuer, audience=settings.audience,
                options={"require": ["iss", "aud", "sub", "iat", "exp"], "enforce_minimum_key_length": True},
            )
            subject = claims["sub"]
            workspace = claim(claims, settings.workspace_claim)
            if not SUBJECT.fullmatch(subject) or not isinstance(workspace, str) or not WORKSPACE_ID.fullmatch(workspace):
                raise jwt.InvalidTokenError("Invalid subject or workspace claim")
        except PyJWKClientConnectionError as error:
            raise HTTPException(status_code=503, detail="暂时无法验证组织凭证") from error
        except (PyJWTError, TypeError, ValueError) as error:
            raise HTTPException(
                status_code=401, detail="需要有效的组织访问令牌",
                headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
            ) from error

        roles = claim(claims, settings.role_claim)
        if isinstance(roles, str):
            roles = [roles]
        valid = {role_map.get(role) for role in roles if isinstance(role, str)} if isinstance(roles, list) else set()
        for role in ROLES:
            if role in valid:
                return Identity(subject, workspace, role)
        raise HTTPException(status_code=403, detail="组织凭证没有工作台角色")

    return resolve_identity


def make_identity_dependency(analyst_token: str, reviewer_token: str, *, oidc: OIDCSettings | None = None):
    if oidc is not None:
        return oidc_identity_dependency(oidc)
    accounts = tuple(
        (token.encode(), Identity(role, "local-workspace", role))
        for role, token in (("analyst", analyst_token), ("reviewer", reviewer_token))
        if token
    )
    if analyst_token and analyst_token == reviewer_token:
        raise ValueError("Analysis and approval require different credentials.")

    def resolve_identity(request: Request) -> Identity:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() == "bearer" and token:
            for expected, identity in accounts:
                if compare_digest(expected, token.encode()):
                    return identity
        raise HTTPException(
            status_code=401, detail="需要有效的工作台凭证",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return resolve_identity
