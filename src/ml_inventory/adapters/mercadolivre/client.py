"""HTTP & OAuth2 (PKCE) client for the official Mercado Livre API using Python stdlib only."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from typing import Any, Callable

from ml_inventory.adapters.mercadolivre.credentials import (
    MercadoLivreConfigStore,
    MercadoLivreState,
)
from ml_inventory.domain.errors import InventoryError, ValidationError
from ml_inventory.domain.normalization import SAO_PAULO_TZ, ensure_aware_sao_paulo

ML_AUTH_URL = "https://auth.mercadolivre.com.br/authorization"
ML_API_BASE = "https://api.mercadolibre.com"

HttpTransport = Callable[[str, str, dict[str, str], bytes | None], tuple[int, bytes]]


class MercadoLivreAPIError(InventoryError):
    """Raised when Mercado Livre OAuth or REST API requests fail."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def generate_pkce_pair() -> tuple[str, str]:
    """Generate a `(code_verifier, code_challenge)` pair for OAuth2 PKCE S256."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def validate_redirect_uri(redirect_uri: str) -> str:
    """Validate that an OAuth redirect URI is a well-formed HTTPS URL without credentials, fragment, or invalid port."""
    cleaned = (redirect_uri or "").strip()
    if not cleaned:
        raise ValidationError("Informe a URL de redirecionamento (HTTPS) do aplicativo no Mercado Livre.")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValidationError(
            "A URL de redirecionamento (https://) contém espaços ou caracteres de controle inválidos."
        )
    if "#" in cleaned:
        raise ValidationError(
            "A URL de redirecionamento (https://) não pode conter fragmentos (#)."
        )
    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except ValueError as exc:
        raise ValidationError(
            "A URL de redirecionamento (https://) está malformada."
        ) from exc
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise ValidationError(
            "A URL de redirecionamento precisa começar com https:// (exigência do Mercado Livre)."
        )
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValidationError(
            "A URL de redirecionamento (https://) não pode conter credenciais (usuário/senha)."
        )
    if "\\" in parsed.netloc:
        raise ValidationError(
            "A URL de redirecionamento (https://) contém caracteres inválidos no domínio."
        )
    if parsed.netloc.endswith(":"):
        raise ValidationError(
            "A URL de redirecionamento (https://) contém uma porta vazia ou inválida."
        )
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValidationError(
            "A URL de redirecionamento (https://) contém uma porta inválida."
        ) from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValidationError(
            "A URL de redirecionamento (https://) contém uma porta inválida (use de 1 a 65535)."
        )
    hostname = parsed.hostname
    if not hostname:
        raise ValidationError(
            "A URL de redirecionamento (https://) precisa informar um domínio válido."
        )
    if (
        hostname.startswith(".")
        or hostname.endswith(".")
        or ".." in hostname
        or any(ch in hostname for ch in ("%", ";", ","))
    ):
        raise ValidationError(
            "A URL de redirecionamento (https://) contém um domínio inválido."
        )
    return cleaned


def _looks_like_url_or_query(value: str) -> bool:
    lowered = value.lower()
    return any(
        token in lowered
        for token in ("://", "?", "#", "&", "/", "code=", "state=", "error=")
    )


def _validate_bare_code(value: str) -> str:
    cleaned = (value or "").strip()
    if not cleaned:
        raise ValidationError("Código de autorização ausente ou vazio.")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValidationError("Código de autorização inválido (contém espaços ou caracteres inválidos).")
    return cleaned


def build_authorization_url(
    *,
    client_id: str,
    redirect_uri: str,
    code_challenge: str,
    state: str,
) -> str:
    """Build the Mercado Livre Brazil OAuth2 authorization URL with PKCE."""
    validated_redirect = validate_redirect_uri(redirect_uri)
    query = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": client_id.strip(),
            "redirect_uri": validated_redirect,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "state": state,
        }
    )
    return f"{ML_AUTH_URL}?{query}"


def extract_code_from_input(
    raw_input: str,
    *,
    expected_state: str | None = None,
    allow_bare_code: bool = True,
) -> str:
    """Extract an OAuth authorization code from a callback URL/query (requiring unique valid `state`) or a bare code."""
    cleaned = (raw_input or "").strip()
    if not cleaned:
        raise ValidationError("Cole o link de retorno ou o código (TG-...) recebido do Mercado Livre.")

    expected = (expected_state or "").strip()
    if _looks_like_url_or_query(cleaned):
        candidate = cleaned if "://" in cleaned else f"https://dummy.local/?{cleaned.lstrip('?')}"
        try:
            parsed = urllib.parse.urlsplit(candidate)
        except ValueError as exc:
            raise ValidationError(
                "A URL de retorno colada é inválida. Verifique o link copiado e tente novamente."
            ) from exc
        params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        if "error" in params:
            err_values = params["error"]
            if len(err_values) != 1:
                raise MercadoLivreAPIError("Mercado Livre retornou parâmetros 'error' duplicados.")
            err_desc = (
                (params.get("error_description", err_values)[0] or "").strip()
                or err_values[0].strip()
                or "erro desconhecido"
            )
            raise MercadoLivreAPIError(f"Mercado Livre recusou a autorização: {err_desc}")
        if not expected:
            raise ValidationError(
                "Não há uma tentativa de autorização pendente com state válido. "
                "Gere um novo link de autorização e tente novamente."
            )
        state_values = params.get("state")
        if not state_values:
            raise ValidationError(
                "O link de retorno não contém o parâmetro de verificação (state). "
                "Cole a URL completa de retorno com 'code' e 'state' ou gere um novo link de autorização."
            )
        if len(state_values) != 1:
            raise ValidationError(
                "O link de retorno contém parâmetros 'state' duplicados. "
                "Gere um novo link de autorização e cole apenas o link novo."
            )
        returned_state = state_values[0].strip()
        if not returned_state or not secrets.compare_digest(returned_state, expected):
            raise ValidationError(
                "O código de verificação (state) da URL não confere com esta tentativa. "
                "Clique em abrir a autorização novamente e cole o link novo."
            )
        code_values = params.get("code")
        if not code_values:
            raise ValidationError("Não foi encontrado o parâmetro 'code=' no link colado.")
        if len(code_values) != 1:
            raise ValidationError(
                "O link de retorno contém parâmetros 'code' duplicados. "
                "Gere um novo link de autorização e cole apenas o link novo."
            )
        return _validate_bare_code(code_values[0])

    if not allow_bare_code:
        raise ValidationError(
            "Cole a URL completa de retorno com os parâmetros 'code' e 'state' válidos."
        )
    if not expected:
        raise ValidationError(
            "Não há uma tentativa de autorização pendente com state válido. "
            "Gere um novo link de autorização antes de informar o código."
        )
    return _validate_bare_code(cleaned)


class MercadoLivreClient:
    """Stateless-session REST & OAuth2 client backed by `MercadoLivreConfigStore`."""

    def __init__(
        self,
        store: MercadoLivreConfigStore,
        *,
        http_request: HttpTransport | None = None,
        timeout: float = 20.0,
    ) -> None:
        self.store = store
        self.timeout = timeout
        self._http_request: HttpTransport = http_request or self._default_http_request
        self._items_bulk_path = "/items/bulk"

    def _default_http_request(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
    ) -> tuple[int, bytes]:
        req = urllib.request.Request(url=url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return int(resp.status), resp.read()
        except urllib.error.HTTPError as exc:
            payload = exc.read()
            return int(exc.code), payload
        except urllib.error.URLError as exc:
            raise MercadoLivreAPIError(
                f"Falha de conexão com o Mercado Livre: {exc.reason}"
            ) from exc

    @staticmethod
    def _decode_json_error(status_code: int, raw: bytes) -> str:
        text = raw.decode("utf-8", errors="replace").strip()
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                msg = data.get("message") or data.get("error_description") or data.get("error")
                if msg:
                    return f"HTTP {status_code}: {msg}"
        except json.JSONDecodeError:
            pass
        return f"HTTP {status_code}: {text[:240] or 'erro inesperado'}"

    def _post_form_json(self, path: str, form_fields: dict[str, str]) -> dict[str, Any]:
        encoded = urllib.parse.urlencode(form_fields).encode("utf-8")
        status_code, body = self._http_request(
            "POST",
            f"{ML_API_BASE}{path}",
            {
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            encoded,
        )
        if status_code >= 400:
            raise MercadoLivreAPIError(
                self._decode_json_error(status_code, body),
                status_code=status_code,
            )
        try:
            parsed = json.loads(body.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise MercadoLivreAPIError("Resposta inválida (não JSON) do Mercado Livre.") from exc
        if not isinstance(parsed, dict):
            raise MercadoLivreAPIError("Formato inesperado na resposta de autenticação do Mercado Livre.")
        return parsed

    def start_oauth(self) -> str:
        """Create PKCE verifier + state, save them, and return the authorization URL."""
        state = self.store.load()
        if not state.configured:
            raise ValidationError(
                "Salve primeiro App ID, Client Secret e URL de redirecionamento (HTTPS) do aplicativo."
            )
        assert state.client_id and state.redirect_uri
        validated_redirect_uri = validate_redirect_uri(state.redirect_uri)
        verifier, challenge = generate_pkce_pair()
        oauth_state = secrets.token_urlsafe(24)
        self.store.update(pkce_verifier=verifier, oauth_state=oauth_state)
        return build_authorization_url(
            client_id=state.client_id,
            redirect_uri=validated_redirect_uri,
            code_challenge=challenge,
            state=oauth_state,
        )

    def exchange_code(
        self,
        code_or_url: str,
        *,
        state_param: str | None = None,
        allow_bare_code: bool = False,
    ) -> MercadoLivreState:
        """Exchange an authorization code (or full callback URL) for OAuth tokens and seller profile."""
        cfg = self.store.load()
        if not cfg.configured:
            raise ValidationError("Configure App ID, Client Secret e URL de redirecionamento primeiro.")
        assert cfg.client_id and cfg.client_secret and cfg.redirect_uri
        validated_redirect_uri = validate_redirect_uri(cfg.redirect_uri)

        expected_state = (cfg.oauth_state or "").strip()
        pkce_verifier = (cfg.pkce_verifier or "").strip()
        if not expected_state or not pkce_verifier:
            raise ValidationError(
                "Não há uma sessão de autorização pendente válida (state/PKCE). "
                "Gere um novo link de autorização e tente novamente."
            )

        if state_param is not None:
            provided_state = state_param.strip()
            if not provided_state or not secrets.compare_digest(provided_state, expected_state):
                raise ValidationError(
                    "O estado de segurança (state) da autorização não confere ou está vazio. "
                    "Tente conectar novamente."
                )
            if _looks_like_url_or_query(code_or_url):
                code = extract_code_from_input(
                    code_or_url,
                    expected_state=expected_state,
                    allow_bare_code=False,
                )
            else:
                code = _validate_bare_code(code_or_url)
        else:
            code = extract_code_from_input(
                code_or_url,
                expected_state=expected_state,
                allow_bare_code=allow_bare_code,
            )

        form = {
            "grant_type": "authorization_code",
            "client_id": cfg.client_id,
            "client_secret": cfg.client_secret,
            "code": code,
            "redirect_uri": validated_redirect_uri,
            "code_verifier": pkce_verifier,
        }

        token_data = self._post_form_json("/oauth/token", form)
        access_token = str(token_data.get("access_token") or "").strip()
        refresh_token = str(token_data.get("refresh_token") or "").strip()
        expires_in = int(token_data.get("expires_in") or 21600)
        if not access_token or not refresh_token:
            raise MercadoLivreAPIError("O Mercado Livre não retornou access_token/refresh_token válidos.")

        expires_at = (datetime.now(SAO_PAULO_TZ) + timedelta(seconds=expires_in)).isoformat()
        self.store.update(
            access_token=access_token,
            refresh_token=refresh_token,
            token_expires_at=expires_at,
            pkce_verifier=None,
            oauth_state=None,
            last_sync_error=None,
        )

        me = self.get_me()
        seller_id = str(me.get("id") or token_data.get("user_id") or "").strip()
        if not seller_id:
            raise MercadoLivreAPIError("Não foi possível identificar o ID do vendedor em /users/me.")
        seller_nickname = str(me.get("nickname") or f"Vendedor {seller_id}").strip()
        return self.store.update(
            seller_id=seller_id,
            seller_nickname=seller_nickname,
        )

    def refresh_tokens(self) -> MercadoLivreState:
        """Refresh access and rotated refresh tokens immediately."""
        cfg = self.store.load()
        if not cfg.configured or not cfg.refresh_token:
            raise MercadoLivreAPIError("Conta do Mercado Livre não conectada ou sem refresh_token.")
        assert cfg.client_id and cfg.client_secret

        token_data = self._post_form_json(
            "/oauth/token",
            {
                "grant_type": "refresh_token",
                "client_id": cfg.client_id,
                "client_secret": cfg.client_secret,
                "refresh_token": cfg.refresh_token,
            },
        )
        access_token = str(token_data.get("access_token") or "").strip()
        refresh_token = str(token_data.get("refresh_token") or cfg.refresh_token).strip()
        expires_in = int(token_data.get("expires_in") or 21600)
        if not access_token:
            raise MercadoLivreAPIError("Falha ao renovar access_token do Mercado Livre.")

        expires_at = (datetime.now(SAO_PAULO_TZ) + timedelta(seconds=expires_in)).isoformat()
        return self.store.update(
            access_token=access_token,
            refresh_token=refresh_token,
            token_expires_at=expires_at,
        )

    def ensure_valid_access_token(self) -> str:
        """Return a valid bearer token, refreshing proactively when within 5 minutes of expiry."""
        cfg = self.store.load()
        if not cfg.access_token:
            if cfg.refresh_token and cfg.configured:
                cfg = self.refresh_tokens()
            else:
                raise MercadoLivreAPIError("Conta do Mercado Livre não está conectada.")

        needs_refresh = False
        if not cfg.token_expires_at:
            needs_refresh = bool(cfg.refresh_token)
        else:
            try:
                exp_dt = ensure_aware_sao_paulo(cfg.token_expires_at)
                if exp_dt <= datetime.now(SAO_PAULO_TZ) + timedelta(minutes=5):
                    needs_refresh = True
            except ValueError:
                needs_refresh = bool(cfg.refresh_token)

        if needs_refresh and cfg.refresh_token:
            cfg = self.refresh_tokens()

        assert cfg.access_token
        return cfg.access_token

    def _api_get_json(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        retry_on_401: bool = True,
    ) -> Any:
        token = self.ensure_valid_access_token()
        url = f"{ML_API_BASE}{path}"
        if params:
            encoded = urllib.parse.urlencode(
                [(k, str(v)) for k, v in params.items() if v is not None]
            )
            if encoded:
                url = f"{url}?{encoded}"

        status_code, body = self._http_request(
            "GET",
            url,
            {
                "Accept": "application/json",
                "Authorization": f"Bearer {token}",
            },
            None,
        )
        if status_code == 401 and retry_on_401:
            self.refresh_tokens()
            return self._api_get_json(path, params=params, retry_on_401=False)

        if status_code >= 400:
            raise MercadoLivreAPIError(
                self._decode_json_error(status_code, body),
                status_code=status_code,
            )
        try:
            return json.loads(body.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise MercadoLivreAPIError(f"Resposta não JSON em {path}.") from exc

    def get_me(self) -> dict[str, Any]:
        """Fetch authenticated seller profile (`GET /users/me`)."""
        data = self._api_get_json("/users/me")
        if not isinstance(data, dict):
            raise MercadoLivreAPIError("Formato inesperado em /users/me.")
        return data

    def search_orders(
        self,
        seller_id: str,
        *,
        date_from_iso: str,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Paginate seller orders created since `date_from_iso`."""
        all_orders: list[dict[str, Any]] = []
        offset = 0
        while True:
            page = self._api_get_json(
                "/orders/search",
                params={
                    "seller": seller_id,
                    "order.date_created.from": date_from_iso,
                    "sort": "date_desc",
                    "limit": limit,
                    "offset": offset,
                },
            )
            results = page.get("results") if isinstance(page, dict) else None
            if not isinstance(results, list) or not results:
                break
            all_orders.extend(r for r in results if isinstance(r, dict))
            paging = page.get("paging") if isinstance(page, dict) else {}
            total = int((paging or {}).get("total") or 0)
            offset += len(results)
            if offset >= total or len(results) < limit:
                break
        return all_orders

    def get_billing_details(
        self,
        period_key: str,
        *,
        document_type: str = "BILL",
        from_id: int | str = 0,
        limit: int = 1000,
    ) -> dict[str, Any]:
        """Fetch one page of Mercado Livre charges and bonuses for a billing period."""
        data = self._api_get_json(
            f"/billing/integration/periods/key/{period_key}/group/ML/details",
            params={
                "document_type": document_type,
                "limit": limit,
                "from_id": from_id,
            },
        )
        if not isinstance(data, dict):
            raise MercadoLivreAPIError("Formato inesperado no relatório de faturamento.")
        return data

    def get_shipment(self, shipping_id: str | int) -> dict[str, Any]:
        """Fetch shipment logistics & delivery status (`GET /shipments/{id}`)."""
        data = self._api_get_json(f"/shipments/{shipping_id}")
        if not isinstance(data, dict):
            raise MercadoLivreAPIError(f"Formato inesperado em /shipments/{shipping_id}.")
        return data

    def list_seller_item_ids(self, seller_id: str) -> list[str]:
        """List active and paused listing IDs (`MLB...`) for the seller."""
        path = f"/users/{seller_id}/items/search"
        ordered: dict[str, None] = {}
        limit = 50
        for status in ("active", "paused"):
            offset = 0
            while True:
                page = self._api_get_json(
                    path,
                    params={"status": status, "limit": limit, "offset": offset},
                )
                results = self._seller_item_results(page)
                paging = page.get("paging") or {}
                raw_total = paging.get("total") if isinstance(paging, dict) else None
                total = int(raw_total) if raw_total is not None else None
                if offset == 0 and total is not None and total > 1000:
                    ordered.update(dict.fromkeys(self._scan_seller_item_ids(path, status, limit)))
                    break
                if not results:
                    if total is not None and offset < total:
                        raise MercadoLivreAPIError("A paginação do catálogo terminou antes do total informado.")
                    break
                ordered.update(dict.fromkeys(results))
                offset += len(results)
                has_more = offset < total if total is not None else len(results) == limit
                if not has_more:
                    break
        return list(ordered)

    @staticmethod
    def _seller_item_results(page: Any) -> list[str]:
        results = page.get("results") if isinstance(page, dict) else None
        if not isinstance(results, list) or any(not isinstance(item, str) or not item.strip() for item in results):
            raise MercadoLivreAPIError("Formato inesperado na busca de anúncios do vendedor.")
        return [item.strip() for item in results]

    def _scan_seller_item_ids(self, path: str, status: str, limit: int) -> list[str]:
        scanned: dict[str, None] = {}
        params = {"status": status, "limit": str(limit), "search_type": "scan"}
        while True:
            page = self._api_get_json(path, params=params)
            if page is None or (isinstance(page, dict) and "results" in page and page["results"] is None):
                break
            results = self._seller_item_results(page)
            if not results:
                break
            scroll_id = page.get("scroll_id") or params.get("scroll_id")
            if not scroll_id or all(item in scanned for item in results):
                raise MercadoLivreAPIError("A busca de anúncios por cursor ficou incompleta.")
            scanned.update(dict.fromkeys(results))
            params["scroll_id"] = scroll_id
        return list(scanned)

    def get_items_details(self, item_ids: list[str]) -> list[dict[str, Any]]:
        """Batch-fetch item payloads in chunks of 20."""
        details: list[dict[str, Any]] = []
        for start in range(0, len(item_ids), 20):
            chunk = item_ids[start : start + 20]
            if not chunk:
                continue
            params = {"ids": ",".join(chunk)}
            try:
                resp = self._api_get_json(self._items_bulk_path, params=params)
            except MercadoLivreAPIError as exc:
                if self._items_bulk_path == "/items" or exc.status_code not in (404, 405, 410):
                    raise
                self._items_bulk_path = "/items"
                resp = self._api_get_json(self._items_bulk_path, params=params)
            if not isinstance(resp, list):
                continue
            for entry in resp:
                if not isinstance(entry, dict):
                    continue
                status = entry.get("status_code", entry.get("code"))
                if status == 200 and isinstance(entry.get("body"), dict):
                    body = entry["body"]
                    if "id" not in body and entry.get("id"):
                        body = {**body, "id": entry["id"]}
                    details.append(body)
                elif status is None and "id" in entry:
                    details.append(entry)
        return details

    def get_fulfillment_stock(self, inventory_id: str) -> dict[str, Any]:
        """Fetch official Fulfillment warehouse breakdown (`GET /inventories/{id}/stock/fulfillment`)."""
        data = self._api_get_json(f"/inventories/{inventory_id}/stock/fulfillment")
        if not isinstance(data, dict):
            raise MercadoLivreAPIError(
                f"Formato inesperado em /inventories/{inventory_id}/stock/fulfillment."
            )
        return data

    def get_user_product_stock(self, user_product_id: str) -> dict[str, Any]:
        """Fetch multi-location stock (`meli_facility` / `selling_address`) via User Products API."""
        data = self._api_get_json(f"/user-products/{user_product_id}/stock")
        if not isinstance(data, dict):
            raise MercadoLivreAPIError(f"Formato inesperado em /user-products/{user_product_id}/stock.")
        return data
