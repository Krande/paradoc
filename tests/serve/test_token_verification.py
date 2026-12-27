"""Which bearer tokens the app accepts by their signature, with keys made here.

The identity provider's discovery document and key set are given directly; everything else is the app's own code.
"""

import base64
import hashlib
import hmac
import json
import time

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
jwt = pytest.importorskip("jwt")
pytest.importorskip("cryptography")

from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa  # noqa: E402
from fastapi import Depends, FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from paradoc.serve import auth  # noqa: E402

ISSUER = "https://idp.example.com"
AUDIENCE = "client"

RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
EC_KEY = ec.generate_private_key(ec.SECP256R1())
ED_KEY = ed25519.Ed25519PrivateKey.generate()


def _jwk(algorithm, key, kid):
    return {**algorithm.to_jwk(key.public_key(), as_dict=True), "kid": kid, "use": "sig"}


JWKS = {
    "keys": [
        _jwk(jwt.algorithms.RSAAlgorithm, RSA_KEY, "rsa"),
        _jwk(jwt.algorithms.ECAlgorithm, EC_KEY, "ec"),
        _jwk(jwt.algorithms.OKPAlgorithm, ED_KEY, "ed"),
    ]
}


@pytest.fixture
def key_lookups(monkeypatch):
    """The key set comes from here instead of the network; the list grows with every fetch."""
    lookups = []

    async def discovery(self):
        return {"jwks_uri": f"{ISSUER}/jwks"}

    def fetch(self):
        lookups.append(self.uri)
        return JWKS

    monkeypatch.setattr(auth._JWKSVerifier, "_discovery_doc", discovery)
    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", fetch)
    return lookups


@pytest.fixture
def client(key_lookups):
    app = FastAPI()
    provider = auth.ProviderConfig(name="idp", issuer=ISSUER, client_id=AUDIENCE, audience=AUDIENCE)
    auth.install(app, auth.AuthConfig(enabled=True, providers=(provider,)))

    @app.get("/me")
    async def me(user: auth.User = Depends(auth.current_user)):
        return {"subject": user.subject}

    # A server error is an answer with status 500 here, as for a real client.
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


def _claims(**changes):
    now = int(time.time())
    return {"iss": ISSUER, "aud": AUDIENCE, "sub": "user-1", "iat": now, "exp": now + 600, **changes}


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _raw_token(header, sign=lambda signing_input: b"signature", payload=None) -> str:
    """A token put together by hand, for what PyJWT refuses to write."""
    header = header if isinstance(header, str) else json.dumps(header)
    payload = payload if payload is not None else json.dumps(_claims())
    signing_input = f"{_b64(header.encode())}.{_b64(payload.encode())}"
    return f"{signing_input}.{_b64(sign(signing_input.encode()))}"


def _get(client, token):
    return client.get("/me", headers={"Authorization": f"Bearer {token}"})


@pytest.mark.parametrize(
    "alg, key, kid",
    [("RS256", RSA_KEY, "rsa"), ("PS256", RSA_KEY, "rsa"), ("ES256", EC_KEY, "ec"), ("EdDSA", ED_KEY, "ed")],
)
def test_a_token_signed_with_the_providers_key_is_accepted(client, alg, key, kid):
    response = _get(client, jwt.encode(_claims(), key, algorithm=alg, headers={"kid": kid}))
    assert response.status_code == 200, response.text
    assert response.json() == {"subject": "user-1"}


def _hs256_with_the_public_key(signing_input):
    pem = RSA_KEY.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    return hmac.new(pem, signing_input, hashlib.sha256).digest()


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(_raw_token({"alg": "HS256", "kid": "rsa"}, _hs256_with_the_public_key), id="HS256"),
        pytest.param(_raw_token({"alg": "none", "kid": "rsa"}, lambda _: b""), id="none"),
        pytest.param(_raw_token({"alg": "XX999", "kid": "rsa"}), id="unknown"),
        pytest.param(_raw_token({"kid": "rsa"}), id="missing"),
        pytest.param(_raw_token({"alg": ["RS256"], "kid": "rsa"}), id="not-a-string"),
    ],
)
def test_other_signature_methods_are_refused_before_a_key_is_looked_up(client, key_lookups, token):
    response = _get(client, token)
    assert response.status_code == 401, response.text
    assert response.json()["detail"] == "signature algorithm not accepted"
    assert key_lookups == []


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(jwt.encode(_claims(), EC_KEY, algorithm="ES256", headers={"kid": "rsa"}), id="ES256-RSA-key"),
        pytest.param(jwt.encode(_claims(), RSA_KEY, algorithm="RS256", headers={"kid": "ec"}), id="RS256-EC-key"),
        pytest.param(jwt.encode(_claims(), ED_KEY, algorithm="EdDSA", headers={"kid": "rsa"}), id="EdDSA-RSA-key"),
        pytest.param(
            jwt.encode(
                _claims(),
                rsa.generate_private_key(public_exponent=65537, key_size=2048),
                algorithm="RS256",
                headers={"kid": "rsa"},
            ),
            id="another-RSA-key",
        ),
        pytest.param(jwt.encode(_claims(), RSA_KEY, algorithm="RS256", headers={"kid": "gone"}), id="unknown-kid"),
        pytest.param(jwt.encode(_claims(), RSA_KEY, algorithm="RS256"), id="no-kid"),
        pytest.param(
            jwt.encode(_claims(exp=float("inf")), RSA_KEY, algorithm="RS256", headers={"kid": "rsa"}),
            id="infinite-exp",
        ),
        pytest.param(_raw_token("[" * 20_000), id="nested-header"),
        pytest.param(_raw_token({"alg": "RS256", "kid": "rsa"}, payload="[" * 20_000), id="nested-claims"),
        pytest.param(_raw_token({"alg": "RS256", "kid": "rsa"}, payload="[]"), id="claims-not-an-object"),
    ],
)
def test_a_token_that_does_not_check_out_is_refused(client, token):
    response = _get(client, token)
    assert response.status_code == 401, response.text
    assert response.headers["WWW-Authenticate"] == "Bearer"
