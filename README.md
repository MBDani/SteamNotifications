# Steam Family Notifier

Monitoriza automáticamente cada 6 horas las bibliotecas de Steam de los miembros de tu grupo familiar mediante GitHub Actions (disparado de forma puntual desde [cron-job.org](https://cron-job.org/) vía `workflow_dispatch`) y envía **un único correo HTML** cuando aparecen juegos nuevos en el pool global de la familia (ya sea por compra, por oferta reclamada a 0 € o al añadir un nuevo miembro).

## Características principales

- **Pool global en `games_cache.json`**: evita avisos duplicados si otro miembro compra un juego que ya estaba en la familia (actualiza `owners` de forma silenciosa).
- **Primera ejecución sin spam**: mientras `initialized` sea `false`, registra todas las bibliotecas actuales, marca `"initialized": true` y finaliza sin enviar correos.
- **Filtro de Préstamo Familiar (`ONLY_FAMILY_SHARABLE`)**: consulta la Steam Store API (`appdetails`) para verificar la categoría `62` (*Préstamo familiar*) y detectar juegos reclamados gratis al 100 % de descuento.
- **Tolerante a fallos y rate limits**: mantiene la caché intacta ante perfiles privados o caídas temporales de Steam, aplica pausas de `1.5s` entre llamadas a `appdetails` con *fallback* ante `HTTP 429`, y garantiza atomicidad **SMTP → JSON → Git** (si falla el envío del correo, no sobrescribe `games_cache.json`).

---

## 1. Requisitos previos en Steam

### A. Hacer públicos los detalles de juegos de cada miembro
Para que la Steam Web API devuelva la biblioteca de un usuario, cada miembro debe configurar en Steam:
1. Ir a su perfil → **Editar perfil** → **Configuración de privacidad**.
2. Poner **Mi perfil** en **Público**.
3. Poner **Detalles de juegos** en **Público**.

### B. Obtener tu `STEAM_API_KEY`
1. Inicia sesión en [https://steamcommunity.com/dev/apikey](https://steamcommunity.com/dev/apikey).
2. Introduce cualquier nombre de dominio (por ejemplo, `localhost` o el nombre de tu repositorio).
3. Acepta las condiciones y copia la clave generada.

### C. Obtener el `SteamID64` de cada miembro
1. Abre el perfil de Steam de cada miembro en el navegador:
   - Si la URL es `https://steamcommunity.com/profiles/76561198000000001`, ese número de 17 dígitos es el `SteamID64`.
   - Si tiene una URL personalizada (`https://steamcommunity.com/id/usuario`), puedes consultar su `SteamID64` en herramientas como [steamid.io](https://steamid.io/) o desde Steam → *Detalles de la cuenta* (aparece bajo el nombre de usuario).
2. Construye un JSON en una sola línea con el formato:
   ```json
   {"Daniel":"76561198000000001","Laura":"76561198000000002"}
   ```

---

## 2. Crear una Contraseña de Aplicación en Gmail

Gmail no permite iniciar sesión por SMTP con tu contraseña habitual. Necesitas una **Contraseña de aplicación**:

1. Entra en tu [Cuenta de Google → Seguridad](https://myaccount.google.com/security).
2. Activa la **Verificación en dos pasos** (si no la tienes ya activada).
3. Busca **Contraseñas de aplicaciones** (o accede directamente a [https://myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords)).
4. Crea una nueva aplicación con el nombre `Steam Family Notifier`.
5. Copia la contraseña de 16 caracteres generada (puedes pegarla sin espacios en `SMTP_PASS`).

---

## 3. Configurar los Secrets en GitHub

En tu repositorio de GitHub, ve a **Settings → Secrets and variables → Actions → New repository secret** y añade:

| Secret | Obligatorio | Descripción / Ejemplo |
| --- | :---: | --- |
| `STEAM_API_KEY` | Sí | Tu clave de la Steam Web API |
| `STEAM_MEMBERS_JSON` | Sí | `{"Daniel":"76561198000000001","Laura":"76561198000000002"}` |
| `SMTP_USER` | Sí | Correo remitente (ej. `tucorreo@gmail.com`) |
| `SMTP_PASS` | Sí | Contraseña de aplicación de Gmail (16 caracteres) |
| `RECIPIENT_EMAILS` | Sí | Correos destino separados por comas (ej. `a@gmail.com,b@gmail.com`) |
| `SMTP_HOST` | No | Servidor SMTP (por defecto: `smtp.gmail.com`) |
| `SMTP_PORT` | No | Puerto SMTP: `465` para SSL (por defecto) o `587` para STARTTLS |
| `ONLY_FAMILY_SHARABLE` | No | `true` (por defecto) o `false` |

> **Permisos de GitHub Actions:** El workflow ya incluye `permissions: contents: write`. Asegúrate en **Settings → Actions → General → Workflow permissions** de que los workflows tengan permiso de lectura y escritura si tu organización lo restringe.

---

## 4. Primera ejecución y automatización con cron-job.org

### Primera ejecución (inicialización)
1. Sube el proyecto a tu repositorio de GitHub.
2. Ve a la pestaña **Actions** → **Check Steam Family Games** → **Run workflow**.
3. En esta primera ejecución, el script rellenará `games_cache.json` con las bibliotecas actuales, cambiará `"initialized": true`, hará commit automático y **no enviará ningún correo**.

### Ejecución automática cada 6 horas (cron-job.org)
El workflow `.github/workflows/check_steam_games.yml` utiliza únicamente `workflow_dispatch` en lugar del `schedule` nativo de GitHub Actions (que puede sufrir retrasos o no dispararse en repositorios privados/bajo carga). La programación cada 6 horas se gestiona desde [cron-job.org](https://cron-job.org/):

1. **Token de GitHub:**
   - Crea un **Personal Access Token** en GitHub (*Fine-grained* limitado a este repositorio con permiso **Actions: Read and write**, o *Classic* con permiso `workflow` si prefieres que no caduque).
2. **Configuración del Cronjob en `cron-job.org`:**
   - **URL:** `https://api.github.com/repos/MBDani/SteamNotifications/actions/workflows/check_steam_games.yml/dispatches`
   - **Execution schedule:** cada **6 horas** (4 ejecuciones/día).
   - **Request method (pestaña Advanced):** `POST`
   - **Headers (pestaña Advanced):**
     - `Authorization`: `Bearer <TU_TOKEN_DE_GITHUB>`
     - `Accept`: `application/vnd.github+json`
     - `Content-Type`: `application/json`
   - **Request body (pestaña Advanced):**
     ```json
     {"ref":"main"}
     ```
3. **Mantenimiento:** Si usaste un *Fine-grained token*, recuerda renovarlo antes de su fecha de expiración (GitHub avisa por correo) y actualizar el header `Authorization` en `cron-job.org`. Si la llamada devuelve `204 No Content`, el disparo es correcto.

---

## 5. Pruebas en local

```bash
python -m venv .venv
# En Windows PowerShell:
.venv\Scripts\Activate.ps1
# En Linux/macOS:
# source .venv/bin/activate

pip install -r requirements.txt
cp .env.example .env
# Edita .env con tus credenciales reales
python main.py
```
