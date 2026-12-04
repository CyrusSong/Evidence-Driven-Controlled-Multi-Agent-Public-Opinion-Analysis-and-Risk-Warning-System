import io
import json
import time
from pathlib import Path
from urllib.error import URLError

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from app.workbench_identity import OIDCSettings
from workbench_main import create_app

FIXTURE = Path(__file__).resolve().parents[1] / "data" / "cpsc_powerbank_seed.json"
WORKBENCH = "/api/workbench"
CHAT = "/api/report-chat"
ISSUER = "https://login.example.test/organization"
AUDIENCE = "shangyu-api"
JWKS_URL = "https://login.example.test/organization/jwks"
IDENTITY = WORKBENCH + "/identity"


@pytest.fixture(scope="module")
def signing_keys():
    return [rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(2)]


class DemoIssuer:
    def __init__(self, signing_keys):
        self.keys = dict(zip(("initial", "rotated"), signing_keys, strict=True))
        self.active_key = "initial"
        self.requests = []
        self.unavailable = False

    def open(self, request, *, timeout):
        self.requests.append((request.full_url, timeout))
        if self.unavailable:
            raise URLError("test issuer unavailable")
        public_key = self.keys[self.active_key].public_key()
        jwk = jwt.algorithms.RSAAlgorithm.to_jwk(public_key, as_dict=True)
        jwk.update(kid=self.active_key, alg="RS256", use="sig")
        return io.BytesIO(json.dumps({"keys": [jwk]}).encode())

    def headers(
        self, *, claims=None, protected=None, signing_key="initial", key_id="initial", algorithm="RS256"
    ):
        now = int(time.time())
        payload = {
            "iss": ISSUER, "aud": [AUDIENCE], "sub": "employee-1", "iat": now, "exp": now + 180,
            "workspace_id": "org-one", "permissions": {"groups": ["shangyu-analyst"]},
        }
        for name, value in (claims or {}).items():
            if value is None:
                payload.pop(name)
            else:
                payload[name] = value
        signature = self.keys[signing_key] if algorithm == "RS256" else b"test-secret-for-hs256" * 2
        token = jwt.encode(payload, signature, algorithm=algorithm, headers={
            "typ": "at+jwt", "kid": key_id, **(protected or {}),
        })
        return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def issuer(monkeypatch, signing_keys):
    stub = DemoIssuer(signing_keys)
    monkeypatch.setattr(jwt.jwks_client.urllib.request, "build_opener", lambda *_: stub)
    return stub


@pytest.fixture
def app(tmp_path):
    settings = OIDCSettings(
        ISSUER, AUDIENCE, JWKS_URL, role_claim="permissions.groups",
        role_map={"shangyu-analyst": "analyst", "shangyu-reviewer": "reviewer"},
    )
    return create_app(
        state_dir=tmp_path, fixture_path=FIXTURE,
        analyst_token="demo-analyst", reviewer_token="demo-reviewer", oidc=settings,
    )


def test_auth_mode_requires_explicit_valid_configuration():
    assert OIDCSettings.from_environment({}) is None
    settings = OIDCSettings.from_environment({
        "SHANGYU_AUTH_MODE": "oidc", "SHANGYU_OIDC_ISSUER": ISSUER,
        "SHANGYU_OIDC_AUDIENCE": AUDIENCE, "SHANGYU_OIDC_JWKS_URL": JWKS_URL,
    })
    assert settings.algorithms == ("RS256",)
    with pytest.raises(ValueError, match="HTTPS"):
        OIDCSettings(ISSUER, AUDIENCE, "http://login.example.test/jwks")
    with pytest.raises(ValueError, match="asymmetric"):
        OIDCSettings(ISSUER, AUDIENCE, JWKS_URL, algorithms=("HS256",))
    with pytest.raises(ValueError, match="must be demo or oidc"):
        OIDCSettings.from_environment({"SHANGYU_AUTH_MODE": "misspelled"})


def test_token_validation_and_demo_token_rejection(app, issuer):
    client = TestClient(app)
    assert client.get(IDENTITY, headers=issuer.headers()).json() == {
        "user_id": "employee-1", "workspace_id": "org-one", "role": "analyst",
    }
    rejected = [
        {},
        {"Authorization": "Bearer demo-analyst"},
        issuer.headers(signing_key="rotated"),
        issuer.headers(claims={"iss": "https://foreign.example.test"}),
        issuer.headers(claims={"aud": ["foreign-api"]}),
        issuer.headers(claims={"exp": 1}),
        issuer.headers(claims={"iat": None}),
        issuer.headers(claims={"nbf": int(time.time()) + 60}),
        issuer.headers(claims={"workspace_id": "other/path"}),
        issuer.headers(protected={"typ": "JWT"}),
        issuer.headers(algorithm="HS256"),
    ]
    for headers in rejected:
        response = client.get(IDENTITY, headers=headers)
        assert response.status_code == 401
        assert response.headers["WWW-Authenticate"] == 'Bearer error="invalid_token"'
    assert client.get(IDENTITY, headers=issuer.headers(claims={
        "permissions": {"groups": ["unmapped-organization-role"]},
    })).status_code == 403
    pinned = issuer.headers(protected={"jku": "https://untrusted.example.test/jwks"})
    assert client.get(IDENTITY, headers=pinned).status_code == 200
    assert issuer.requests == [(JWKS_URL, 4)]


def test_jwks_rotation_and_outage(app, issuer, monkeypatch):
    before_rotation = time.monotonic()
    monkeypatch.setattr(jwt.jwks_client, "time", type("Clock", (), {"monotonic": staticmethod(lambda: before_rotation)}))
    client = TestClient(app)
    issuer.unavailable = True
    assert client.get(IDENTITY, headers=issuer.headers()).status_code == 503
    issuer.unavailable = False
    assert client.get(IDENTITY, headers=issuer.headers()).status_code == 200
    issuer.active_key = "rotated"
    rotated = issuer.headers(signing_key="rotated", key_id="rotated")
    assert client.get(IDENTITY, headers=rotated).status_code == 401
    before_rotation += 6
    assert client.get(IDENTITY, headers=rotated).status_code == 200
    assert client.get(IDENTITY, headers=issuer.headers()).status_code == 401
    assert issuer.requests == [(JWKS_URL, 4)] * 3


def test_verified_workspace_and_role_apply_to_review_chat_and_mcp(app, issuer):
    analyst = issuer.headers()
    reviewer_claim = {"permissions": {"groups": ["shangyu-analyst", "shangyu-reviewer"]}}
    reviewer = issuer.headers(claims={**reviewer_claim, "sub": "employee-reviewer"})
    outsider = issuer.headers(claims={**reviewer_claim, "workspace_id": "org-two"})
    same_workspace_other_user = issuer.headers(claims={"sub": "another-employee"})
    with TestClient(app, base_url="http://localhost") as client:
        assert client.post(WORKBENCH + "/imports/fixture", headers=analyst).status_code == 403
        documents = [
            {
                "source_type": "public_incident_report", "source_record_id": f"incident-{index}",
                "source_url": f"https://example.test/incidents/{index}", "published_at": "2025-01-03",
                "brand": "Example", "models": ["A0"], "theme": "电池安全",
                "text": f"公开事故报告样例 {index}。",
            }
            for index in range(2)
        ]
        imported = client.post(WORKBENCH + "/imports", headers=analyst, json={
            "format": "json", "content": json.dumps(documents), "authorized": True,
        })
        assert imported.json() == {"inserted": 2, "duplicates": 0}
        assert client.get(WORKBENCH + "/documents", headers=outsider).json() == {"documents": []}
        event = client.post(WORKBENCH + "/events", headers=analyst, json={
            "subject": "Example A0", "theme": "电池安全", "window_start": "2025-01-01", "window_end": "2025-01-04",
        })
        event_path = WORKBENCH + "/events/" + event.json()["event_id"]
        queued = client.post(event_path + "/research", headers=analyst, json={"request_id": "oidc-review"})
        assert queued.status_code == 202
        job_path = WORKBENCH + "/jobs/" + queued.json()["job_id"]
        job = client.get(job_path, headers=analyst).json()
        assert job["status"] == "completed"
        report_id = job["report_id"]
        report_path = WORKBENCH + f"/reports/{report_id}"
        for path in (event_path, job_path, report_path, report_path + "/download"):
            assert client.get(path, headers=outsider).status_code == 404
        assert client.get(report_path, headers=analyst).json()["risk"]["level"] == "medium"
        review = {"decision": "approve", "reason": "已按样例核对证据"}
        for headers, expected in ((analyst, 403), (outsider, 404), (reviewer, 200)):
            response = client.post(report_path + "/review", headers=headers, json=review)
            assert response.status_code == expected
        assert response.json()["reviewed_by"] == "employee-reviewer"
        assert client.get(WORKBENCH + "/alerts", headers=outsider).json() == {"alerts": []}

        assert client.post(CHAT + "/sessions", headers=outsider, json={"report_id": report_id}).status_code == 404
        session = client.post(CHAT + "/sessions", headers=analyst, json={"report_id": report_id})
        assert session.status_code == 201
        session_path = CHAT + "/sessions/" + session.json()["session_id"]
        assert client.get(session_path, headers=analyst).status_code == 200
        assert client.get(session_path, headers=outsider).status_code == 404
        assert client.get(session_path, headers=same_workspace_other_user).status_code == 404

        mcp_request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "get_report", "arguments": {"report_id": report_id},
        }}
        mcp_accept = {"Accept": "application/json, text/event-stream"}
        assert client.post("/mcp/", headers=mcp_accept, json=mcp_request).status_code == 401
        own = client.post("/mcp/", headers={**mcp_accept, **analyst}, json=mcp_request).json()["result"]
        other = client.post("/mcp/", headers={**mcp_accept, **outsider}, json=mcp_request).json()["result"]
        assert own["structuredContent"]["report_id"] == report_id
        assert other["isError"] is True
        assert "structuredContent" not in other
