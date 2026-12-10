"""Steam Family Notifier.

Monitoriza periódicamente las bibliotecas de Steam de los miembros de un grupo
familiar y envía una notificación por correo electrónico HTML cuando aparecen
juegos nuevos en el pool global de la familia.
"""

from __future__ import annotations

import html
import json
import logging
import os
import smtplib
import ssl
import sys
import time
from dataclasses import dataclass, field
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any

import requests

# ---------------------------------------------------------------------------
# Constantes
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent
CACHE_FILE = BASE_DIR / "games_cache.json"
ENV_FILE = BASE_DIR / ".env"

STEAM_OWNED_GAMES_URL = (
    "https://api.steampowered.com/IPlayerService/GetOwnedGames/v1/"
)
STEAM_APP_DETAILS_URL = "https://store.steampowered.com/api/appdetails"
STEAM_STORE_APP_URL = "https://store.steampowered.com/app/{appid}/"

FAMILY_SHARING_CATEGORY_ID = 62
REQUEST_TIMEOUT_SECONDS = 15
APPDETAILS_SLEEP_SECONDS = 1.5

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("steam_family_notifier")


# ---------------------------------------------------------------------------
# Modelos de datos
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Config:
    """Configuración cargada desde variables de entorno."""

    steam_api_key: str
    steam_members: dict[str, str]
    smtp_host: str
    smtp_port: int
    smtp_user: str
    smtp_pass: str
    recipient_emails: list[str]
    only_family_sharable: bool


@dataclass
class EnrichedGame:
    """Información enriquecida de un juego nuevo para la notificación."""

    appid: str
    name: str
    owners: list[str] = field(default_factory=list)
    store_url: str = ""
    header_image: str = ""
    acquisition_label: str = "Desconocido"
    price_display: str = "Desconocido"
    is_free_offer: bool = False
    family_sharable: bool | None = None  # True, False o None (Desconocido)
    family_sharing_label: str = "Desconocido"


# ---------------------------------------------------------------------------
# Utilidades de configuración
# ---------------------------------------------------------------------------


def load_dotenv_if_present(env_path: Path | None = None) -> None:
    """Carga variables desde un archivo .env local sin sobrescribir el entorno."""
    path = env_path if env_path is not None else ENV_FILE
    if not path.is_file():
        return

    try:
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip()
            if (
                len(value) >= 2
                and value[0] == value[-1]
                and value[0] in ("'", '"')
            ):
                value = value[1:-1]
            os.environ.setdefault(key, value)
    except OSError as exc:
        logger.warning("No se pudo leer el archivo .env local: %s", exc)


def parse_bool_env(name: str, default: bool) -> bool:
    """Interpreta una variable de entorno booleana."""
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "y", "on", "si", "sí"}


def load_config() -> Config:
    """Lee y valida la configuración desde las variables de entorno."""
    load_dotenv_if_present()

    steam_api_key = os.getenv("STEAM_API_KEY", "").strip()
    if not steam_api_key:
        logger.error("Falta la variable de entorno obligatoria: STEAM_API_KEY")
        sys.exit(1)

    members_raw = os.getenv("STEAM_MEMBERS_JSON", "").strip()
    if not members_raw:
        logger.error(
            "Falta la variable de entorno obligatoria: STEAM_MEMBERS_JSON"
        )
        sys.exit(1)

    try:
        parsed_members = json.loads(members_raw)
        if not isinstance(parsed_members, dict) or not parsed_members:
            raise ValueError("Debe ser un objeto JSON no vacío.")
        steam_members: dict[str, str] = {
            str(name).strip(): str(steam_id).strip()
            for name, steam_id in parsed_members.items()
            if str(name).strip() and str(steam_id).strip()
        }
        if not steam_members:
            raise ValueError("No contiene pares válidos Nombre -> SteamID64.")
    except (json.JSONDecodeError, ValueError) as exc:
        logger.error("STEAM_MEMBERS_JSON no es válido: %s", exc)
        sys.exit(1)

    smtp_host = os.getenv("SMTP_HOST", "smtp.gmail.com").strip() or "smtp.gmail.com"
    smtp_port_raw = os.getenv("SMTP_PORT", "465").strip() or "465"
    try:
        smtp_port = int(smtp_port_raw)
    except ValueError:
        logger.error("SMTP_PORT debe ser un número entero válido: %s", smtp_port_raw)
        sys.exit(1)

    smtp_user = os.getenv("SMTP_USER", "").strip()
    smtp_pass = os.getenv("SMTP_PASS", "").strip()

    recipients_raw = os.getenv("RECIPIENT_EMAILS", "")
    recipient_emails = [
        email.strip() for email in recipients_raw.split(",") if email.strip()
    ]

    only_family_sharable = parse_bool_env("ONLY_FAMILY_SHARABLE", default=True)

    return Config(
        steam_api_key=steam_api_key,
        steam_members=steam_members,
        smtp_host=smtp_host,
        smtp_port=smtp_port,
        smtp_user=smtp_user,
        smtp_pass=smtp_pass,
        recipient_emails=recipient_emails,
        only_family_sharable=only_family_sharable,
    )


# ---------------------------------------------------------------------------
# Persistencia (games_cache.json)
# ---------------------------------------------------------------------------


def load_cache(cache_path: Path | None = None) -> dict[str, Any]:
    """Carga el archivo de caché global o devuelve una estructura vacía."""
    path = cache_path if cache_path is not None else CACHE_FILE
    default_cache: dict[str, Any] = {"initialized": False, "known_apps": {}}

    if not path.is_file():
        logger.info(
            "No se encontró %s. Se iniciará en modo de primera ejecución.",
            path.name,
        )
        return default_cache

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            logger.warning(
                "%s no tiene un formato válido. Se usará estructura vacía.",
                path.name,
            )
            return default_cache
        initialized = bool(data.get("initialized", False))
        known_apps = data.get("known_apps", {})
        if not isinstance(known_apps, dict):
            known_apps = {}
        return {"initialized": initialized, "known_apps": known_apps}
    except (OSError, json.JSONDecodeError) as exc:
        logger.error("Error leyendo %s: %s", path.name, exc)
        sys.exit(1)


def save_cache(cache: dict[str, Any], cache_path: Path | None = None) -> None:
    """Guarda games_cache.json en disco de forma atómica y ordenada."""
    path = cache_path if cache_path is not None else CACHE_FILE
    sorted_known_apps = {
        appid: {
            "name": entry.get("name", f"App {appid}"),
            "owners": list(entry.get("owners", [])),
        }
        for appid, entry in sorted(
            cache.get("known_apps", {}).items(),
            key=lambda item: int(item[0]) if item[0].isdigit() else item[0],
        )
    }
    payload = {
        "initialized": bool(cache.get("initialized", False)),
        "known_apps": sorted_known_apps,
    }

    temp_path = path.with_suffix(".json.tmp")
    content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    temp_path.write_text(content, encoding="utf-8")
    os.replace(temp_path, path)
    logger.info(
        "Caché guardada en %s (initialized=%s, total_juegos=%d).",
        path.name,
        payload["initialized"],
        len(sorted_known_apps),
    )


# ---------------------------------------------------------------------------
# Clientes de Steam API
# ---------------------------------------------------------------------------


def fetch_owned_games(
    session: requests.Session,
    api_key: str,
    member_name: str,
    steam_id: str,
) -> list[dict[str, Any]] | None:
    """Consulta la biblioteca de un miembro en la Steam Web API.

    Devuelve la lista de juegos o None si el perfil es privado o falla la API.
    """
    params = {
        "key": api_key,
        "steamid": steam_id,
        "include_appinfo": 1,
        "include_played_free_games": 0,
    }

    try:
        response = session.get(
            STEAM_OWNED_GAMES_URL,
            params=params,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        payload = response.json()
    except requests.exceptions.RequestException as exc:
        logger.warning(
            "Error al consultar GetOwnedGames para %s (%s): %s. "
            "Se mantienen intactos los datos previos.",
            member_name,
            steam_id,
            exc,
        )
        return None
    except ValueError as exc:
        logger.warning(
            "Respuesta JSON inválida de GetOwnedGames para %s (%s): %s.",
            member_name,
            steam_id,
            exc,
        )
        return None

    response_data = payload.get("response")
    if not isinstance(response_data, dict) or "games" not in response_data:
        logger.warning(
            "No se obtuvo la clave 'games' para %s (%s). "
            "Es posible que su biblioteca esté en Privado o Solo amigos. "
            "Se mantienen intactos los datos previos.",
            member_name,
            steam_id,
        )
        return None

    games = response_data["games"]
    if not isinstance(games, list):
        logger.warning(
            "Formato inesperado en 'games' para %s (%s).",
            member_name,
            steam_id,
        )
        return None

    logger.info(
        "Biblioteca obtenida para %s: %d juegos.",
        member_name,
        len(games),
    )
    return games


def fetch_app_details(
    session: requests.Session,
    appid: str,
    fallback_name: str,
    owners: list[str],
) -> EnrichedGame:
    """Enriquece un appid con la Steam Store API (appdetails).

    Ante HTTP 429 o cualquier fallo, aplica fallback con el nombre previo y
    marca precio y compatibilidad como 'Desconocido'.
    """
    store_url = STEAM_STORE_APP_URL.format(appid=appid)
    fallback_game = EnrichedGame(
        appid=appid,
        name=fallback_name,
        owners=list(owners),
        store_url=store_url,
        header_image="",
        acquisition_label="Desconocido",
        price_display="Desconocido",
        is_free_offer=False,
        family_sharable=None,
        family_sharing_label="Desconocido",
    )

    params = {"appids": appid, "cc": "es", "l": "spanish"}

    try:
        response = session.get(
            STEAM_APP_DETAILS_URL,
            params=params,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        if response.status_code == 429:
            logger.warning(
                "Rate limit (HTTP 429) al consultar appdetails para %s (%s). "
                "Aplicando fallback.",
                appid,
                fallback_name,
            )
            return fallback_game
        response.raise_for_status()
        payload = response.json()
    except (requests.exceptions.RequestException, ValueError) as exc:
        logger.warning(
            "Error al consultar appdetails para %s (%s): %s. Aplicando fallback.",
            appid,
            fallback_name,
            exc,
        )
        return fallback_game

    app_entry = payload.get(str(appid))
    if not isinstance(app_entry, dict) or not app_entry.get("success"):
        logger.warning(
            "appdetails sin éxito para %s (%s). Aplicando fallback.",
            appid,
            fallback_name,
        )
        return fallback_game

    data = app_entry.get("data")
    if not isinstance(data, dict):
        logger.warning(
            "appdetails sin bloque 'data' para %s (%s). Aplicando fallback.",
            appid,
            fallback_name,
        )
        return fallback_game

    name = str(data.get("name") or fallback_name).strip()
    header_image = str(data.get("header_image") or "").strip()

    # Filtro Family Sharing (categoría 62)
    categories = data.get("categories")
    has_family_sharing = False
    if isinstance(categories, list):
        has_family_sharing = any(
            isinstance(cat, dict) and cat.get("id") == FAMILY_SHARING_CATEGORY_ID
            for cat in categories
        )

    family_sharing_label = (
        "Compatible con Préstamo Familiar"
        if has_family_sharing
        else "No compartible en familia"
    )

    # Detección de ofertas a 0 € (100 % descuento) o gratuito
    is_free = bool(data.get("is_free", False))
    price_overview = data.get("price_overview")

    is_free_offer = False
    if isinstance(price_overview, dict):
        discount_percent = price_overview.get("discount_percent", 0)
        final_price = price_overview.get("final")
        final_formatted = str(price_overview.get("final_formatted") or "").strip()

        if discount_percent == 100 or final_price == 0 or is_free:
            is_free_offer = True
            acquisition_label = "Reclamado gratis (Oferta 0 €)"
            price_display = "0,00 € (100 % dto.)" if discount_percent == 100 else "Gratis"
        else:
            acquisition_label = "Nueva compra"
            price_display = final_formatted or "Precio no disponible"
    elif is_free:
        is_free_offer = True
        acquisition_label = "Reclamado gratis (Oferta 0 €)"
        price_display = "Gratis"
    else:
        acquisition_label = "Nueva compra"
        price_display = "Precio no disponible"

    return EnrichedGame(
        appid=appid,
        name=name,
        owners=list(owners),
        store_url=store_url,
        header_image=header_image,
        acquisition_label=acquisition_label,
        price_display=price_display,
        is_free_offer=is_free_offer,
        family_sharable=has_family_sharing,
        family_sharing_label=family_sharing_label,
    )


# ---------------------------------------------------------------------------
# Construcción y envío de correo HTML
# ---------------------------------------------------------------------------


def build_email_content(games: list[EnrichedGame]) -> tuple[str, str, str]:
    """Genera el asunto, cuerpo de texto plano y cuerpo HTML para el correo."""
    count = len(games)
    if count == 1:
        subject = f"🎮 Nuevo juego en la familia de Steam: {games[0].name}"
    else:
        subject = f"🎮 {count} nuevos juegos en la familia de Steam"

    # Texto plano alternativo
    plain_lines = [
        f"Se han detectado {count} nuevo(s) juego(s) en el grupo familiar de Steam:",
        "",
    ]
    for game in games:
        owners_text = ", ".join(game.owners)
        plain_lines.append(
            f"- {game.name} | Propietario(s): {owners_text} | "
            f"{game.acquisition_label} ({game.price_display}) | "
            f"{game.family_sharing_label} | {game.store_url}"
        )
    plain_body = "\n".join(plain_lines)

    # Tarjetas HTML
    cards_html: list[str] = []
    for game in games:
        safe_name = html.escape(game.name)
        safe_owners = html.escape(", ".join(game.owners))
        safe_url = html.escape(game.store_url, quote=True)
        safe_acq = html.escape(game.acquisition_label)
        safe_price = html.escape(game.price_display)
        safe_fs = html.escape(game.family_sharing_label)

        if game.is_free_offer:
            acq_bg = "#1b4332"
            acq_color = "#95d5b2"
        elif game.acquisition_label == "Desconocido":
            acq_bg = "#3d3d3d"
            acq_color = "#d4d4d4"
        else:
            acq_bg = "#1b3a57"
            acq_color = "#66c0f4"

        if game.family_sharable is True:
            fs_bg = "#1b4332"
            fs_color = "#a3e635"
        elif game.family_sharable is False:
            fs_bg = "#5c1a1a"
            fs_color = "#fca5a5"
        else:
            fs_bg = "#3d3d3d"
            fs_color = "#d4d4d4"

        if game.header_image:
            safe_img = html.escape(game.header_image, quote=True)
            img_block = (
                f'<a href="{safe_url}" target="_blank" style="text-decoration:none;">'
                f'<img src="{safe_img}" alt="{safe_name}" '
                f'style="display:block;width:100%;max-width:460px;height:auto;'
                f'border-radius:6px 6px 0 0;" />'
                f"</a>"
            )
        else:
            img_block = ""

        price_suffix = (
            f" · {safe_price}"
            if game.acquisition_label == "Nueva compra"
            and game.price_display != "Desconocido"
            else ""
        )

        card = f"""
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0"
               style="max-width:460px;margin:0 auto 20px auto;background-color:#1b2838;
                      border:1px solid #2a475e;border-radius:6px;overflow:hidden;">
          <tr>
            <td style="padding:0;">{img_block}</td>
          </tr>
          <tr>
            <td style="padding:16px 18px;">
              <h2 style="margin:0 0 8px 0;font-size:18px;line-height:1.3;color:#ffffff;">
                <a href="{safe_url}" target="_blank"
                   style="color:#ffffff;text-decoration:none;">{safe_name}</a>
              </h2>
              <p style="margin:0 0 12px 0;font-size:14px;color:#c7d5e0;">
                <strong>Propietario:</strong> {safe_owners}
              </p>
              <div style="margin-bottom:14px;">
                <span style="display:inline-block;padding:4px 10px;margin:0 6px 6px 0;
                             border-radius:4px;font-size:12px;font-weight:bold;
                             background-color:{acq_bg};color:{acq_color};">
                  {safe_acq}{price_suffix}
                </span>
                <span style="display:inline-block;padding:4px 10px;margin:0 6px 6px 0;
                             border-radius:4px;font-size:12px;font-weight:bold;
                             background-color:{fs_bg};color:{fs_color};">
                  {safe_fs}
                </span>
              </div>
              <a href="{safe_url}" target="_blank"
                 style="display:inline-block;padding:9px 16px;background-color:#66c0f4;
                        color:#171a21;font-size:13px;font-weight:bold;
                        text-decoration:none;border-radius:4px;">
                Ver en Steam &rarr;
              </a>
            </td>
          </tr>
        </table>
        """
        cards_html.append(card)

    plural_intro = (
        "Hay <strong>1 juego nuevo</strong> disponible en la biblioteca familiar de Steam:"
        if count == 1
        else f"Hay <strong>{count} juegos nuevos</strong> disponibles en la biblioteca familiar de Steam:"
    )

    html_body = f"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{html.escape(subject)}</title>
</head>
<body style="margin:0;padding:0;background-color:#171a21;
             font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;
             color:#c7d5e0;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0"
         style="background-color:#171a21;padding:24px 12px;">
    <tr>
      <td align="center">
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0"
               style="max-width:520px;margin:0 auto;">
          <tr>
            <td style="text-align:center;padding-bottom:20px;">
              <h1 style="margin:0 0 8px 0;font-size:22px;color:#66c0f4;">
                Steam Family Notifier
              </h1>
              <p style="margin:0;font-size:15px;color:#c7d5e0;">
                {plural_intro}
              </p>
            </td>
          </tr>
          <tr>
            <td>
              {"".join(cards_html)}
            </td>
          </tr>
          <tr>
            <td style="text-align:center;padding-top:12px;font-size:12px;color:#8f98a0;">
              Enviado automáticamente por Steam Family Notifier.
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>
"""
    return subject, plain_body, html_body


def send_email_notification(config: Config, games: list[EnrichedGame]) -> None:
    """Envía el correo agrupado vía SMTP. Lanza excepción si falla."""
    if not config.smtp_user or not config.smtp_pass or not config.recipient_emails:
        raise ValueError(
            "Configuración SMTP incompleta: verifica SMTP_USER, SMTP_PASS y RECIPIENT_EMAILS."
        )

    subject, plain_body, html_body = build_email_content(games)

    message = MIMEMultipart("alternative")
    message["Subject"] = subject
    message["From"] = config.smtp_user
    message["To"] = ", ".join(config.recipient_emails)
    message.attach(MIMEText(plain_body, "plain", "utf-8"))
    message.attach(MIMEText(html_body, "html", "utf-8"))

    ssl_context = ssl.create_default_context()

    logger.info(
        "Enviando correo a %d destinatario(s) vía %s:%d...",
        len(config.recipient_emails),
        config.smtp_host,
        config.smtp_port,
    )

    if config.smtp_port == 465:
        with smtplib.SMTP_SSL(
            config.smtp_host,
            config.smtp_port,
            context=ssl_context,
            timeout=30,
        ) as server:
            server.login(config.smtp_user, config.smtp_pass)
            server.sendmail(
                config.smtp_user,
                config.recipient_emails,
                message.as_string(),
            )
    else:
        with smtplib.SMTP(
            config.smtp_host,
            config.smtp_port,
            timeout=30,
        ) as server:
            server.ehlo()
            server.starttls(context=ssl_context)
            server.ehlo()
            server.login(config.smtp_user, config.smtp_pass)
            server.sendmail(
                config.smtp_user,
                config.recipient_emails,
                message.as_string(),
            )

    logger.info("Correo enviado con éxito (%d juego(s) notificados).", len(games))


# ---------------------------------------------------------------------------
# Flujo principal
# ---------------------------------------------------------------------------


def process_libraries(
    config: Config,
    cache: dict[str, Any],
    session: requests.Session,
) -> tuple[bool, list[str], int]:
    """Recorre todos los miembros y actualiza el pool global en memoria.

    Devuelve:
        - cache_modified: si hubo cambios respecto al estado previo.
        - newly_discovered_appids: lista ordenada de appids nuevos en el pool global.
        - successful_members: número de miembros consultados con éxito.
    """
    known_apps: dict[str, dict[str, Any]] = cache["known_apps"]
    newly_discovered_appids: list[str] = []
    newly_discovered_set: set[str] = set()
    cache_modified = False
    successful_members = 0

    for member_name, steam_id in config.steam_members.items():
        games = fetch_owned_games(
            session=session,
            api_key=config.steam_api_key,
            member_name=member_name,
            steam_id=steam_id,
        )
        if games is None:
            continue

        successful_members += 1

        for game in games:
            raw_appid = game.get("appid")
            if raw_appid is None:
                continue

            appid = str(raw_appid)
            game_name = str(game.get("name") or f"App {appid}").strip()

            if appid not in known_apps:
                known_apps[appid] = {
                    "name": game_name,
                    "owners": [member_name],
                }
                newly_discovered_appids.append(appid)
                newly_discovered_set.add(appid)
                cache_modified = True
            else:
                entry = known_apps[appid]
                owners = entry.setdefault("owners", [])
                if member_name not in owners:
                    owners.append(member_name)
                    cache_modified = True
                    if appid not in newly_discovered_set:
                        logger.info(
                            "Actualización silenciosa: %s añadido como propietario de %s (%s).",
                            member_name,
                            entry.get("name", game_name),
                            appid,
                        )

    return cache_modified, newly_discovered_appids, successful_members


def enrich_and_filter_games(
    config: Config,
    cache: dict[str, Any],
    new_appids: list[str],
    session: requests.Session,
) -> list[EnrichedGame]:
    """Enriquece los juegos nuevos con la Store API y aplica ONLY_FAMILY_SHARABLE."""
    known_apps = cache["known_apps"]
    games_to_notify: list[EnrichedGame] = []

    logger.info(
        "Enriqueciendo %d juego(s) nuevo(s) con Steam Store API...",
        len(new_appids),
    )

    for index, appid in enumerate(new_appids):
        if index > 0:
            time.sleep(APPDETAILS_SLEEP_SECONDS)

        entry = known_apps[appid]
        enriched = fetch_app_details(
            session=session,
            appid=appid,
            fallback_name=entry["name"],
            owners=entry["owners"],
        )

        # Actualizar nombre en caché si la Store API devolvió uno más limpio
        if enriched.name:
            entry["name"] = enriched.name

        if config.only_family_sharable and enriched.family_sharable is False:
            logger.info(
                "Descartado de notificación (no compartible en familia): %s (%s). "
                "Registrado igualmente en caché.",
                enriched.name,
                appid,
            )
            continue

        games_to_notify.append(enriched)

    return games_to_notify


def main() -> None:
    """Punto de entrada principal del script."""
    logger.info("Iniciando Steam Family Notifier...")
    config = load_config()
    cache = load_cache()
    is_initialized = bool(cache.get("initialized", False))

    with requests.Session() as session:
        session.headers.update({"User-Agent": "SteamFamilyNotifier/1.0"})

        cache_modified, new_appids, successful_members = process_libraries(
            config=config,
            cache=cache,
            session=session,
        )

        # Caso 1: Primera ejecución (inicialización sin envío de correos)
        if not is_initialized:
            if successful_members == 0:
                logger.error(
                    "No se pudo consultar la biblioteca de ningún miembro durante la inicialización. "
                    "Abortando sin marcar initialized=true."
                )
                sys.exit(1)

            cache["initialized"] = True
            save_cache(cache)
            logger.info(
                "Inicialización completada con %d juegos registrados. "
                "No se enviará ningún correo en esta primera ejecución.",
                len(cache["known_apps"]),
            )
            return

        # Caso 2: Ejecuciones posteriores
        if not new_appids:
            if cache_modified:
                save_cache(cache)
                logger.info(
                    "Solo hubo actualizaciones silenciosas de propietarios. Sin correo."
                )
            else:
                logger.info("No se detectaron novedades en las bibliotecas.")
            return

        logger.info(
            "Detectados %d juego(s) nuevo(s) en el pool global.",
            len(new_appids),
        )

        games_to_notify = enrich_and_filter_games(
            config=config,
            cache=cache,
            new_appids=new_appids,
            session=session,
        )

        # Atomicidad SMTP -> JSON: solo guardar si el envío SMTP tiene éxito
        if games_to_notify:
            try:
                send_email_notification(config, games_to_notify)
            except Exception as exc:
                logger.error(
                    "Error al enviar el correo SMTP: %s. "
                    "Abortando ANTES de guardar %s para reintentar en el próximo ciclo.",
                    exc,
                    CACHE_FILE.name,
                )
                sys.exit(1)
        else:
            logger.info(
                "Todos los juegos nuevos fueron filtrados por ONLY_FAMILY_SHARABLE=true. "
                "No se envía correo, pero se guarda la caché."
            )

        if cache_modified:
            save_cache(cache)

    logger.info("Ejecución finalizada correctamente.")


if __name__ == "__main__":
    main()
