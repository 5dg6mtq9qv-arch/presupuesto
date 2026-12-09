import base64
import hashlib
import json
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.db import OperationalError, ProgrammingError


class TelegramError(Exception):
    """Safe Telegram error that can be shown without exposing the bot token."""


@dataclass(frozen=True)
class TelegramRuntimeConfig:
    enabled: bool
    token: str
    chat_id: str
    timeout: int
    source: str

    @property
    def configured(self):
        return bool(self.enabled and self.token and self.chat_id)


def _fernet():
    root = settings.TELEGRAM_CONFIG_ENCRYPTION_KEY or settings.SECRET_KEY
    digest = hashlib.sha256(f"taskbudget-telegram-config:{root}".encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_telegram_token(value):
    token = str(value or "").strip()
    if not token:
        return ""
    return _fernet().encrypt(token.encode("utf-8")).decode("ascii")


def decrypt_telegram_token(value):
    if not value:
        return ""
    try:
        return _fernet().decrypt(str(value).encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeError):
        return ""


def get_telegram_runtime_config():
    try:
        from .models import ConfiguracionTelegram

        database_config = ConfiguracionTelegram.objects.order_by("pk").first()
    except (OperationalError, ProgrammingError):
        database_config = None

    if database_config is None:
        return TelegramRuntimeConfig(False, "", "", 15, "none")
    return TelegramRuntimeConfig(
        enabled=database_config.activo,
        token=database_config.get_token(),
        chat_id=database_config.chat_id.strip(),
        timeout=max(5, min(database_config.timeout_segundos, 60)),
        source="database",
    )


def _telegram_api_call(config, method, payload=None):
    if not config.token:
        raise TelegramError("Falta configurar el token del bot.")
    request = Request(
        f"https://api.telegram.org/bot{config.token}/{method}",
        data=json.dumps(payload or {}).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=config.timeout) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode("utf-8")).get("description")
        except (json.JSONDecodeError, UnicodeDecodeError):
            detail = None
        raise TelegramError(detail or f"Telegram respondió con HTTP {exc.code}.") from exc
    except URLError as exc:
        raise TelegramError("No se pudo conectar con Telegram.") from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise TelegramError("Telegram devolvió una respuesta inválida.") from exc

    if not result.get("ok"):
        raise TelegramError(result.get("description") or "Telegram rechazó la solicitud.")
    return result.get("result")


def test_telegram_token(config=None):
    config = config or get_telegram_runtime_config()
    return _telegram_api_call(config, "getMe")


def send_telegram_message(text, config=None, *, parse_mode=None):
    config = config or get_telegram_runtime_config()
    if not config.configured:
        return False
    payload = {
        "chat_id": config.chat_id,
        "text": str(text)[:4096],
        "link_preview_options": {"is_disabled": True},
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    _telegram_api_call(config, "sendMessage", payload)
    return True


def resolve_user_telegram_config(user, config=None):
    config = config or get_telegram_runtime_config()
    if not config.enabled or not config.token:
        return None
    perfil = getattr(user, "perfil", None)
    if perfil is not None and not perfil.recibir_recordatorios_telegram:
        return None
    user_chat_id = (perfil.telegram_chat_id if perfil is not None else "").strip()
    chat_id = user_chat_id or (config.chat_id if getattr(user, "is_superuser", False) else "")
    if not chat_id:
        return None
    return TelegramRuntimeConfig(
        enabled=True,
        token=config.token,
        chat_id=chat_id,
        timeout=config.timeout,
        source=config.source,
    )


def send_telegram_message_to_user(user, text, config=None):
    user_config = resolve_user_telegram_config(user, config=config)
    if not user_config or not user_config.configured:
        return False
    return send_telegram_message(text, config=user_config)


def get_telegram_bot_username(config=None, *, persist=True):
    from .models import ConfiguracionTelegram

    config = config or get_telegram_runtime_config()
    if not config.enabled or not config.token:
        return ""
    db_cfg = ConfiguracionTelegram.objects.order_by("pk").first()
    if db_cfg and db_cfg.bot_username:
        return db_cfg.bot_username.strip().lstrip("@")
    try:
        info = test_telegram_token(config) or {}
    except TelegramError:
        return ""
    username = str(info.get("username") or "").strip().lstrip("@")
    if username and persist and db_cfg and db_cfg.bot_username != username:
        db_cfg.bot_username = username
        db_cfg.save(update_fields=["bot_username", "actualizado"])
    return username


def get_telegram_connect_url(user, config=None):
    from .models import PerfilUsuario

    config = config or get_telegram_runtime_config()
    if not config.enabled or not config.token:
        return ""
    username = get_telegram_bot_username(config=config)
    if not username:
        return ""
    perfil, _ = PerfilUsuario.objects.get_or_create(usuario=user)
    token = perfil.ensure_telegram_link_token()
    return f"https://t.me/{username}?start={token}"


def sync_telegram_links(config=None):
    from .models import ConfiguracionTelegram, PerfilUsuario

    config = config or get_telegram_runtime_config()
    if not config.enabled or not config.token:
        return 0
    db_cfg = ConfiguracionTelegram.objects.order_by("pk").first()
    last_id = db_cfg.last_update_id if db_cfg else 0
    payload = {"timeout": 0, "allowed_updates": ["message"]}
    if last_id > 0:
        payload["offset"] = last_id + 1
    updates = _telegram_api_call(config, "getUpdates", payload) or []
    if not isinstance(updates, list):
        return 0

    linked = 0
    max_update_id = last_id
    for item in updates:
        if not isinstance(item, dict):
            continue
        update_id = int(item.get("update_id") or 0)
        if update_id > max_update_id:
            max_update_id = update_id
        msg = item.get("message") or {}
        text = str(msg.get("text") or "").strip()
        chat = msg.get("chat") or {}
        chat_id = str(chat.get("id") or "").strip()
        if not text.startswith("/start") or not chat_id:
            continue
        parts = text.split(maxsplit=1)
        if len(parts) < 2:
            continue
        token = parts[1].strip()
        if not token:
            continue
        perfil = PerfilUsuario.objects.filter(telegram_link_token=token).select_related("usuario").first()
        if not perfil:
            continue
        perfil.telegram_chat_id = chat_id
        perfil.telegram_link_token = ""
        perfil.recibir_recordatorios_telegram = True
        perfil.save(
            update_fields=[
                "telegram_chat_id",
                "telegram_link_token",
                "recibir_recordatorios_telegram",
                "actualizado",
            ]
        )
        linked += 1
        try:
            _telegram_api_call(
                config,
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": "✅ ¡Listo! Tu cuenta quedó conectada. Aquí recibirás tus recordatorios de tareas.",
                    "link_preview_options": {"is_disabled": True},
                },
            )
        except TelegramError:
            pass

    if db_cfg and max_update_id > db_cfg.last_update_id:
        db_cfg.last_update_id = max_update_id
        db_cfg.save(update_fields=["last_update_id", "actualizado"])
    return linked
