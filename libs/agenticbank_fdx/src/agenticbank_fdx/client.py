"""What a PSP does to act for a customer at one bank: ask for a consent, get a token, call.

The customer's part, showing and approving the consent, is not here. A PSP never sees the
customer's session or device.
"""

from __future__ import annotations

import hashlib
import secrets
import time
from collections.abc import Callable, Mapping
from typing import Any, Protocol

from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePrivateKey

from .errors import RUN_ID_HEADER
from .fapi import b64url, generate_p256, sign_client_assertion, sign_dpop

__all__ = ["Http", "PspClient"]

_ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"


class Http(Protocol):
    """A plain HTTP client. The answer has ``status_code``, ``text`` and ``json()``."""

    def request(
        self, method: str, url: str, *, headers: Any = None, json: Any = None, data: Any = None
    ) -> Any: ...


class PspClient:
    """One PSP at one bank, for one customer at a time.

    ``cert_sha256`` is for a bank that binds tokens to a certificate (``fapi_variant: mtls``).
    Without it, every call carries a DPoP proof.
    """

    def __init__(
        self,
        http: Http,
        client_id: str,
        signing_key: EllipticCurvePrivateKey,
        *,
        cert_sha256: str | None = None,
        base_url: str = "http://testserver",
        clock: Callable[[], int] = lambda: int(time.time()),
    ) -> None:
        self._http = http
        self._client_id = client_id
        self._signing_key = signing_key
        self._dpop_key = generate_p256()
        self._cert = cert_sha256
        self._base_url = base_url
        self._clock = clock
        self._verifiers: dict[str, str] = {}
        self._token = ""
        self.consent_id = ""
        self.run_id: str | None = None  # the PSP's own statement, sent with each payment

    def ask_for_consent(self, customer_id: str, *, scopes: str, **terms: Any) -> str:
        """Create a consent and push the request. The customer opens the returned URI."""
        own = self._get_token({"grant_type": "client_credentials"})
        body = {"customer_id": customer_id, "scopes": scopes, **terms}
        made = self._call(own, "POST", "/fdx/v6/payment-consents", body)
        _require(made, 200)
        consent_id = str(made.json()["consentId"])
        return self.push(customer_id, consent_id, scopes)

    def push(self, customer_id: str, consent_id: str, scopes: str) -> str:
        """Ask for a token under a consent that exists already."""
        verifier = secrets.token_urlsafe(32)
        form = {
            **self._proof_of_identity("/oauth/par"),
            "client_id": self._client_id,
            "redirect_uri": f"https://{self._client_id}.test/cb",
            "scope": scopes,
            "code_challenge": b64url(hashlib.sha256(verifier.encode()).digest()),
            "code_challenge_method": "S256",
            "consent_id": consent_id,
            "sub": customer_id,
        }
        pushed = self._http.request("POST", "/oauth/par", data=form)
        _require(pushed, 200)
        self._verifiers[consent_id] = verifier
        self.consent_id = consent_id
        return str(pushed.json()["request_uri"])

    def redeem(self, code: str) -> None:
        """Exchange the code that the customer's approval gave for a token."""
        verifier = self._verifiers.pop(self.consent_id)
        form = {"grant_type": "authorization_code", "code": code, "code_verifier": verifier}
        self._token = self._get_token(form)

    def request(self, method: str, path: str, *, json: Any = None) -> Any:
        """Call the open-banking API with the customer's token."""
        return self._call(self._token, method, path, json)

    # --- internals --------------------------------------------------------- #
    def _call(self, token: str, method: str, path: str, body: Any) -> Any:
        url = self._base_url + path.partition("?")[0]
        headers = self._binding(method, url, token)
        headers["Authorization"] = f"{'Bearer' if self._cert else 'DPoP'} {token}"
        if self.run_id is not None:
            headers[RUN_ID_HEADER] = self.run_id
        return self._http.request(method, path, headers=headers, json=body)

    def _get_token(self, form: Mapping[str, str]) -> str:
        path = "/oauth/token"
        headers = self._binding("POST", self._base_url + path, None)
        data = {**self._proof_of_identity(path), **form}
        issued = self._http.request("POST", path, headers=headers, data=data)
        _require(issued, 200)
        return str(issued.json()["access_token"])

    def _proof_of_identity(self, path: str) -> dict[str, str]:
        signed = sign_client_assertion(
            self._signing_key,
            self._client_id,
            self._base_url + path,
            self._clock(),
            secrets.token_urlsafe(16),
        )
        return {"client_assertion": signed, "client_assertion_type": _ASSERTION_TYPE}

    def _binding(self, method: str, url: str, token: str | None) -> dict[str, str]:
        """The header that shows that the token belongs to this PSP."""
        if self._cert is not None:
            return {"X-Client-Cert-Sha256": self._cert}
        jti = secrets.token_urlsafe(16)
        proof = sign_dpop(self._dpop_key, method, url, self._clock(), jti, access_token=token)
        return {"DPoP": proof}


def _require(answer: Any, status: int) -> None:
    if answer.status_code != status:
        raise RuntimeError(f"the bank refused: {answer.status_code} {answer.text}")
