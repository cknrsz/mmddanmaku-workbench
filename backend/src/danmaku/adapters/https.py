"""System trust and private diagnostics for outbound HTTPX clients."""

import logging
import os
import ssl
import sys

import httpx

from danmaku.diagnostics import current_log, event, private_http_request


_VERIFY_REASONS = {
    9: "certificate is not yet valid",
    10: "certificate has expired",
    18: "self-signed leaf certificate",
    19: "self-signed certificate in certificate chain",
    20: "unable to get local issuer certificate",
    21: "unable to verify the first certificate",
    23: "certificate revoked",
    26: "unsuitable certificate purpose",
    62: "hostname mismatch",
    64: "IP address mismatch",
    0x800B0101: "certificate expired or not yet valid",
    0x800B0109: "certificate chain ends in an untrusted root",
    0x800B010A: "certificate chain could not be built",
    0x800B010C: "certificate revoked",
    0x800B010F: "hostname mismatch",
    0x800B0110: "unsuitable certificate purpose",
    0x80092013: "certificate revocation server unavailable",
}


def system_tls_context() -> ssl.SSLContext:
    try:
        import truststore

        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:
        raise RuntimeError(
            "System TLS could not initialize. Check the platform trust store and reinstall the backend dependencies."
        ) from None


def _trust_source() -> str:
    if sys.platform == "win32":
        return "windows_cryptoapi"
    if sys.platform == "darwin":
        return "macos_security"
    if os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR"):
        return "openssl_with_ca_environment"
    return "openssl_system"


def _verification_error(error: BaseException) -> ssl.SSLCertVerificationError | None:
    pending = [error]
    seen = set()
    while pending:
        cause = pending.pop()
        if id(cause) in seen:
            continue
        seen.add(id(cause))
        if isinstance(cause, ssl.SSLCertVerificationError):
            return cause
        if isinstance(cause, BaseExceptionGroup):
            pending.extend(cause.exceptions)
        pending.extend(item for item in (cause.__context__, cause.__cause__) if item is not None)
    return None


class HttpsClient(httpx.AsyncClient):
    def __init__(self, name: str, *, trust_env: bool = False, transport: httpx.AsyncBaseTransport | None = None,
                 timeout: float = 5):
        self._tls_client_name = name
        self._proxy_mode = "environment_and_os" if trust_env and transport is None else "direct"
        self._proxy_transports: dict[httpx.AsyncBaseTransport, str] = {}
        hooks = {"response": [self._log_peer]} if transport is None else None
        super().__init__(verify=system_tls_context(), follow_redirects=False, trust_env=trust_env,
                         transport=transport, timeout=timeout, event_hooks=hooks)

    def _init_proxy_transport(self, proxy: httpx.Proxy, **options) -> httpx.AsyncBaseTransport:
        # HTTPX supplies the destination context separately from the TLS context for the proxy socket.
        if proxy.url.scheme == "https":
            proxy = httpx.Proxy(proxy.url, auth=proxy.auth, headers=proxy.headers, ssl_context=system_tls_context())
        transport = super()._init_proxy_transport(proxy, **options)
        self._proxy_transports[transport] = proxy.url.scheme
        return transport

    def _tls_fields(self, url: httpx.URL) -> dict:
        return {
            "tls_client": self._tls_client_name,
            "target_host": url.raw_host.decode("ascii"),
            "trust_source": _trust_source(),
            "proxy_mode": self._proxy_mode,
            "proxy_transport": self._proxy_transports.get(self._transport_for_url(url), "direct"),
        }

    async def send(self, request: httpx.Request, **options) -> httpx.Response:
        private = private_http_request.set(True)
        try:
            return await super().send(request, **options)
        except (httpx.RequestError, ssl.SSLError) as error:
            if (certificate_error := _verification_error(error)) is not None:
                target = request.url
                if isinstance(error, httpx.RequestError):
                    try:
                        target = error.request.url
                    except RuntimeError:
                        pass
                code = getattr(certificate_error, "verify_code", None)
                if type(code) is not int:
                    code = None
                reason = _VERIFY_REASONS.get(code, "certificate verification failed")
                event("tls", "certificate_verification_failed", logging.WARNING, repeat=True,
                      verify_code=code, verify_reason=reason, **self._tls_fields(target))
            raise
        finally:
            private_http_request.reset(private)

    async def _log_peer(self, response: httpx.Response) -> None:
        sink = current_log()
        if sink is None or sink.level > logging.DEBUG:
            return
        stream = response.extensions.get("network_stream")
        if response.url.scheme != "https" or stream is None:
            return
        try:
            ssl_object = stream.get_extra_info("ssl_object")
            peer = ssl_object.getpeercert() if ssl_object is not None else None
        except (AttributeError, OSError, ValueError):
            return
        if not peer:
            return
        issuer = ", ".join(value for group in peer.get("issuer", ()) for name, value in group
                           if name in {"commonName", "organizationName"})
        event("tls", "peer_verified", logging.DEBUG, repeat=True, issuer=" ".join(issuer.split())[:256] or None,
              not_before=peer.get("notBefore"), not_after=peer.get("notAfter"), **self._tls_fields(response.url))
