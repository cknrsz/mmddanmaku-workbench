import asyncio
import hashlib
import re
import secrets
import webbrowser
from base64 import urlsafe_b64encode
from dataclasses import dataclass
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import jwt

from danmaku.diagnostics import upstream
from danmaku.domain.chatgpt import ChatGPTModel, model_catalog
from danmaku.domain.workbench import WorkbenchError

ISSUER = "https://auth.openai.com"
RESOURCE = "https://api.openai.com/v1"
AUTHORIZE = ISSUER + "/api/accounts/authorize"
TOKEN = ISSUER + "/api/accounts/oauth/token"
JWKS = ISSUER + "/.well-known/jwks.json"
DISCOVERY = ISSUER + "/.well-known/openid-configuration"
CALLBACK = "/auth/callback"
DYNAMIC_CLIENT = "dynamic_agent_client"
SCOPES = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
TOKEN_ERRORS = {
    "invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired",
    "refresh_token_invalidated", "refresh_token_reused", "invalid_client",
}


def oauth_error(code: str, message: str, *, temporary: bool = False) -> WorkbenchError:
    return WorkbenchError(503 if temporary else 409, code, message, temporary)


@dataclass
class Authorization:
    client_id: str | None
    host_id: str
    consent: bool = False

    async def run(self) -> tuple[str, str, str, str, str]:
        state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
        result: asyncio.Future[tuple[str, str]] = asyncio.get_running_loop().create_future()
        connections: set[asyncio.Task] = set()

        async def receive(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            task = asyncio.current_task()
            assert task is not None
            connections.add(task)
            valid = False
            try:
                async with asyncio.timeout(5):
                    request = (await reader.readuntil(b"\r\n\r\n")).decode("ascii")
                    method, target, _ = request.split("\r\n", 1)[0].split()
                    url = urlsplit(target)
                    query = parse_qs(url.query, keep_blank_values=True, max_num_fields=20)
                    if method != "GET" or url.path != CALLBACK or url.netloc or url.scheme or result.done():
                        return
                    if any(len(values) != 1 for values in query.values()):
                        return
                    received = query.get("state", [""])[0]
                    if not received.isascii() or not secrets.compare_digest(received, state):
                        return
                    if "error" in query:
                        result.set_exception(oauth_error("chatgpt_consent_declined", "ChatGPT 授权未完成"))
                        return
                    code = query.get("code", [""])[0]
                    client_id = query.get("client_id", [self.client_id or ""])[0]
                    if not code or not re.fullmatch(r"oaiapp_[a-zA-Z0-9_-]{1,200}", client_id) or (
                        self.client_id and client_id != self.client_id
                    ):
                        result.set_exception(oauth_error("chatgpt_callback_invalid", "ChatGPT 返回的注册信息无效"))
                        return
                    valid = True
                    result.set_result((code, client_id))
            except (ValueError, OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError) as exc:
                upstream("chatgpt", "oauth_callback", error=exc, private=True)
            finally:
                body = (
                    "已收到授权结果，请返回弹幕迁移工作台。" if valid else "此授权回调无效，请返回弹幕迁移工作台。"
                ).encode("utf-8")
                status = "200 OK" if valid else "400 Bad Request"
                try:
                    writer.write((
                        f"HTTP/1.1 {status}\r\nContent-Type: text/plain; charset=utf-8\r\n"
                        f"Content-Length: {len(body)}\r\nCache-Control: no-store\r\n"
                        "Referrer-Policy: no-referrer\r\nConnection: close\r\n\r\n"
                    ).encode("ascii") + body)
                finally:
                    writer.close()
                    connections.discard(task)

        try:
            server = await asyncio.start_server(receive, "127.0.0.1", 0, limit=16384)
            async with server:
                redirect = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}{CALLBACK}"
                query = {
                    "client_id": self.client_id or DYNAMIC_CLIENT, "ext_agent_host_id": self.host_id,
                    "response_type": "code", "redirect_uri": redirect, "scope": SCOPES, "resource": RESOURCE,
                    "state": state, "nonce": nonce, "code_challenge_method": "S256",
                    "code_challenge": urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("="),
                }
                if self.client_id is None:
                    query["agent_name_hint"] = "弹幕迁移工作台"
                if self.consent:
                    query["prompt"] = "consent"
                if not await asyncio.to_thread(webbrowser.open, f"{AUTHORIZE}?{urlencode(query)}"):
                    raise oauth_error("chatgpt_browser_unavailable", "无法打开默认浏览器")
                code, client_id = await asyncio.wait_for(result, timeout=300)
                return code, client_id, verifier, redirect, nonce
        except TimeoutError:
            raise oauth_error("chatgpt_login_timeout", "ChatGPT 登录已超时，请重试") from None
        except OSError:
            raise oauth_error("chatgpt_browser_unavailable", "无法启动 ChatGPT 本地登录") from None
        finally:
            for connection in connections:
                connection.cancel()
            await asyncio.gather(*connections, return_exceptions=True)
            if result.done() and not result.cancelled():
                result.exception()
            else:
                result.cancel()


class OAuth:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def _request(self, method: str, url: str, *, operation: str, **kwargs) -> httpx.Response:
        try:
            response = await self.client.request(method, url, timeout=10, **kwargs)
            if not response.is_success:
                upstream("chatgpt", operation, response)
            return response
        except httpx.RequestError as exc:
            upstream("chatgpt", operation, error=exc, private=True)
            raise oauth_error("chatgpt_unavailable", "暂时无法连接 ChatGPT 授权服务", temporary=True) from None

    async def tokens(self, client_id: str, **fields: str) -> dict:
        response = await self._request("POST", TOKEN, operation="oauth_token",
                                       data={"client_id": client_id, "resource": RESOURCE, **fields})
        if response.status_code >= 500 or response.status_code == 429:
            raise oauth_error("chatgpt_unavailable", "ChatGPT 授权服务暂不可用", temporary=True)
        try:
            body = response.json()
            if not isinstance(body, dict):
                raise ValueError
        except (ValueError, RecursionError) as exc:
            upstream("chatgpt", "oauth_token_decode", response, error=exc, private=True)
            raise oauth_error("chatgpt_token_invalid", "ChatGPT 返回的授权数据无效") from None
        if not response.is_success:
            code = body.get("error")
            if isinstance(code, str) and code in TOKEN_ERRORS:
                upstream("chatgpt", "oauth_token_rejected", response, code=code)
                raise oauth_error(code, "ChatGPT 授权已失效，请重新登录")
            raise oauth_error("chatgpt_token_invalid", "ChatGPT 拒绝了授权请求")
        return body

    async def models(self, access_token: str) -> list[ChatGPTModel]:
        response = await self._request("GET", RESOURCE + "/models", operation="models",
                                       headers={"Authorization": f"Bearer {access_token}"})
        if response.status_code == 401:
            raise oauth_error("chatgpt_token_rejected", "ChatGPT 未接受当前授权")
        if response.status_code == 403:
            raise oauth_error("chatgpt_models_forbidden", "当前 ChatGPT 账户无法读取订阅模型，请检查账户权限")
        if not response.is_success:
            raise oauth_error("chatgpt_models_unavailable", "暂时无法读取 ChatGPT 模型", temporary=True)
        try:
            items = response.json()["models"]
            if not isinstance(items, list):
                raise ValueError
            return model_catalog(items)
        except (KeyError, TypeError, ValueError, RecursionError) as exc:
            upstream("chatgpt", "models_decode", response, error=exc, private=True)
            raise oauth_error("chatgpt_models_invalid", "ChatGPT 返回的模型目录格式无效") from None

    async def identity(self, token: str, client_id: str, nonce: str | None = None) -> dict:
        response = await self._request("GET", JWKS, operation="oauth_jwks")
        if not response.is_success:
            raise oauth_error("chatgpt_unavailable", "暂时无法读取 ChatGPT 签名密钥", temporary=True)
        try:
            header = jwt.get_unverified_header(token)
            if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
                raise ValueError
            keys = jwt.PyJWKSet.from_dict(response.json()).keys
            key = next(k for k in keys if k.key_id == header["kid"] and k.public_key_use in (None, "sig"))
            required = ["iss", "aud", "exp", "sub"]
            if nonce is not None:
                required.append("nonce")
            claims = jwt.decode(token, key.key, algorithms=["RS256"], issuer=ISSUER, audience=client_id,
                                options={"require": required})
            if (nonce is not None and claims["nonce"] != nonce) or not claims["sub"] or (
                isinstance(claims["aud"], list) and len(claims["aud"]) > 1 and claims.get("azp") != client_id
            ):
                raise ValueError
            return claims
        except (jwt.PyJWTError, ValueError, StopIteration, TypeError, KeyError, RecursionError) as exc:
            upstream("chatgpt", "oauth_identity", response, error=exc, private=True)
            raise oauth_error("chatgpt_identity_invalid", "无法验证 ChatGPT 账户身份") from None

    async def revoke(self, client_id: str, refresh_token: str) -> bool:
        for attempt in range(3):
            try:
                response = await self._request("GET", DISCOVERY, operation="oauth_discovery")
                if response.status_code >= 500:
                    raise oauth_error("chatgpt_unavailable", "", temporary=True)
                endpoint = response.json().get("revocation_endpoint") if response.is_success else None
                if not isinstance(endpoint, str) or not endpoint.startswith(ISSUER + "/"):
                    return False
                url = urlsplit(endpoint)
                if url.query or url.fragment or url.hostname != "auth.openai.com" or "\\" in endpoint:
                    return False
                revoked = await self._request("POST", endpoint, operation="oauth_revoke", data={
                    "client_id": client_id, "token": refresh_token, "token_type_hint": "refresh_token",
                })
                if revoked.status_code < 500:
                    return revoked.status_code == 200
            except WorkbenchError:
                pass
            except (ValueError, AttributeError, RecursionError) as exc:
                upstream("chatgpt", "oauth_revoke_decode", error=exc, private=True)
                return False
            if attempt < 2:
                await asyncio.sleep(0.25 * (2 ** attempt))
        return False
