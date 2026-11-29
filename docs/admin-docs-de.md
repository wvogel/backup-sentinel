# Backup Sentinel -- Admin- / Deployment-Dokumentation

## Inhaltsverzeichnis

1. [Voraussetzungen](#voraussetzungen)
2. [Schnellstart](#schnellstart)
3. [Umgebungsvariablen](#umgebungsvariablen)
4. [OAuth2-Proxy-Konfiguration](#oauth2-proxy-konfiguration)
5. [Cluster-Onboarding](#cluster-onboarding)
6. [Erscheinungsbild](#erscheinungsbild)
7. [Datenbank-Verwaltung](#datenbank-verwaltung)
8. [HTTPS / Reverse Proxy](#https--reverse-proxy)
9. [GitLab-CI/CD-Deployment](#gitlab-cicd-deployment)
10. [Monitoring](#monitoring)
11. [Aktualisierung](#aktualisierung)

---

## Voraussetzungen

- **Docker** >= 24.0
- **Docker Compose** v2 (das `docker compose`-Plugin)
- Ein **Reverse Proxy** mit TLS-Terminierung (z. B. Nginx Proxy Manager, Traefik, Caddy)
- Ein **OIDC-fähiger Identity Provider** (Keycloak, Azure Entra ID, Google, GitHub etc.)
- Eine **Valkey-/Redis-Instanz** für OAuth2-Proxy-Session-Storage (kann geteilt werden)
- Ausgehende HTTPS-Konnektivität zu den Proxmox-PVE/PBS-API-Endpunkten

### Proxmox-Kompatibilität

Backup Sentinel wird gegen folgende Proxmox-Versionen getestet:

| Komponente                  | Getestete Versionen | Hinweise                                    |
|-----------------------------|---------------------|---------------------------------------------|
| Proxmox VE (PVE)            | 8.x, 9.x            | API v2 (`/api2/json`)                       |
| Proxmox Backup Server (PBS) | 3.x, 4.x            | API v2                                      |

Ältere Versionen funktionieren möglicherweise, werden aber nicht regelmäßig getestet. Falls Sie Backup Sentinel gegen eine ältere Version einsetzen, öffnen Sie gerne ein Issue mit Ihren Ergebnissen.

API-Tokens (die Bootstrap-Skripte richten sie ein, siehe [Cluster-Onboarding](#cluster-onboarding)):
- PVE: Benutzer `backup-sentinel@pve`, Token `<cluster-slug>-collector` (ohne Privilege-Separation), Rolle `PVEAuditor` auf `/` und die eigene Rolle `BackupSentinelBackupList` (`Datastore.AllocateSpace`, `VM.Backup`, `VM.Config.Disk`) auf `/`. PVE kennt keinen rein lesenden Weg, Backup-Volumes aufzulisten: Im Inhalt eines Storages erscheint ein Backup nur mit `Datastore.Allocate` auf dem Storage oder mit `Datastore.AllocateSpace` plus `VM.Backup` auf der VM. Die eigene Rolle nimmt den engeren zweiten Weg – sie kann die Storage-Konfiguration nicht ändern, könnte aber Backups starten oder löschen. `VM.Config.Disk` kommt für die Restzeit-Schätzung dazu: Bei laufenden Voll-Lesedurchläufen liest Backup Sentinel die belegte Größe der VM-Disks (`GET …/storage/<id>/content/<volid>`), und PVE gibt diese Volume-Info nur mit `VM.Config.Disk` (oder `Datastore.Allocate` auf dem Storage) heraus. Ein rein lesendes Recht gibt es auch dafür nicht: `VM.Config.Disk` erlaubt zugleich, die Disks einer VM zu ändern. Backup Sentinel selbst sendet nur lesende Anfragen. Wer das Recht nicht vergeben will, nimmt es aus der Rolle; die Schätzung läuft dann ohne Belegungsinfo.
- PBS: Benutzer `backup-sentinel@pbs`, Token `<cluster-slug>-collector`, Rollen `Audit` auf `/`, `RemoteAudit` auf `/remote` und `DatastoreReader` auf `/datastore` für Benutzer und Token (PBS-Privilege-Separation: wirksam ist die Schnittmenge aus beiden). Alle drei sind rein lesend. `Audit` deckt Datastores, Namespaces, Snapshots, Belegung, laufende Tasks (Garbage Collection, Verify) und Task-Logs ab. `RemoteAudit` braucht es für Sync-Jobs mit einem Remote und für die Remotes selbst: Ohne sie listet PBS beides nicht, und die Kopien verschwinden aus dem Backup-Diagramm. `DatastoreReader` braucht es für den Platzbedarf je Gast (siehe „Platzbedarf je Gast“ unten). Den Zertifikats-Fingerabdruck liest die Anwendung aus der TLS-Verbindung, nicht über die Zertifikats-API (die bräuchte `Sys.Modify`).
- PBS-Verbindung, Felder in Einstellungen → Cluster: **Namespace** beschränkt die Verbindung auf einen Namespace samt Unter-Namespaces (z. B. das Ziel eines Pull-Syncs; leer = nur Root). **Aliase** sind weitere Hostnamen oder IPs, unter denen PVE oder ein Sync-Remote diesen PBS kennt. Normalerweise erkennt Backup Sentinel einen PBS selbst (Fingerprint, Name, DNS, Zertifikat per TLS); Aliase braucht es nur, wenn er unter dem anderen Namen nicht erreichbar ist, etwa in einem getrennten Backup-Netz.

---

## Schnellstart

```bash
# 1. Repository klonen
git clone https://github.com/wvogel/backup-sentinel.git
cd backup-sentinel

# 2. Konfigurationsdateien erstellen
cp .env.example .env
cp oauth2-proxy.env.example oauth2-proxy.env

# 3. Beide Dateien mit Ihren Werten bearbeiten
#    - .env              -> Datenbank-Passwort, Secret Key, Zeitzone, APP_URL
#    - oauth2-proxy.env  -> OIDC Client-ID/Secret, Issuer-URL, Cookie-Secret

# 4. Externe Docker-Netzwerke sicherstellen
docker network create shared-npm    2>/dev/null || true
docker network create shared-valkey 2>/dev/null || true

# 5. Stack starten
docker compose up -d --build

# 6. Pruefen
docker compose ps
curl -s https://backup-sentinel.example.com/healthz
```

Der Stack besteht aus drei Containern:

| Container                | Port   | Zweck                          |
|--------------------------|--------|--------------------------------|
| `postgres`               | 5432   | Datenbank (nur intern)         |
| `backup-sentinel`        | 80     | FastAPI-Anwendung              |
| `oauth2-backup-sentinel` | 4180   | OAuth2-Proxy (öffentlich)     |

Ihr Reverse Proxy sollte den Traffic an den OAuth2-Proxy-Container auf Port **4180** weiterleiten.

---

## Umgebungsvariablen

### Anwendung (`.env`)

| Variable | Standard | Beschreibung |
|----------|----------|--------------|
| `APP_URL` | `https://backup-sentinel.example.com` | Öffentliche URL der Anwendung. Wird in E-Mail-Benachrichtigungen und Bootstrap-Skripten verwendet. |
| `DB_NAME` | `backup_reports` | PostgreSQL-Datenbankname. |
| `DB_USER` | `backup_reports` | PostgreSQL-Benutzer. |
| `DB_PASSWORD` | `backup_reports` | PostgreSQL-Passwort. **In Produktion ändern** -- und `BSENTINEL_DATABASE_URL` mit anpassen. |
| `BSENTINEL_DATABASE_URL` | `postgresql://backup_reports:backup_reports@postgres:5432/backup_reports` | Vollständiger PostgreSQL-Connection-String. Wird **nicht** aus `DB_*` abgeleitet: Wer `DB_NAME`, `DB_USER` oder `DB_PASSWORD` ändert, muss ihn passend setzen. Auch für eine externe Datenbank. |
| `BSENTINEL_SECRET_KEY` | *(leer)* | **Pflicht** – ohne gültigen Schlüssel startet die Anwendung nicht. Fernet-Schlüssel, mit dem die Secrets in der Datenbank verschlüsselt werden (PVE-/PBS-API-Tokens, Enrollment-Secrets, Restore-Server-Zugang, SMTP-Passwort, Gotify-Token); er sichert außerdem die Prüfkette des Audit-Logs. Eine Kopie außerhalb des Servers aufbewahren: ohne ihn sind die Tokens nicht lesbar. Generieren mit: `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` |
| `BSENTINEL_SECRET_KEY_OLD` | *(leer)* | Frühere Schlüssel, kommagetrennt – nur für einen Schlüsselwechsel. **Den Schlüssel nie einfach ersetzen:** Die gespeicherten Tokens lassen sich nur mit dem Schlüssel lesen, mit dem sie verschlüsselt wurden. Zum Wechseln den neuen Schlüssel in `BSENTINEL_SECRET_KEY` und den bisherigen hier eintragen und neu starten; der Start verschlüsselt alles mit dem neuen Schlüssel, danach kann die Zeile entfallen. Passt der Schlüssel nicht zu den gespeicherten Secrets, bleiben diese unangetastet, das Log nennt sie (`BSENTINEL_SECRET_KEY does not fit …`), und die betroffenen Verbindungen arbeiten erst wieder mit dem richtigen Schlüssel. |
| `BSENTINEL_ADMINS` | *(leer)* | Wer alles darf: E-Mail-Adressen, Benutzernamen oder IdP-Gruppen, kommagetrennt. Siehe [Rollen](#rollen). |
| `BSENTINEL_ALLOW_ANONYMOUS` | `false` | Nur, um die App lokal **ohne** Proxy zu betreiben. Standardmäßig wird eine Anfrage ohne den vom OAuth2-Proxy weitergereichten Benutzer mit 401 abgelehnt (außer `/healthz`, `/metrics` und den Bootstrap-Endpunkten); wer den Port der App am Proxy vorbei erreicht, bekommt also nichts. |
| `BSENTINEL_OPERATORS` | *(leer)* | Wer den Betrieb führt (Syncs und Restore-Tests starten, Tests eintragen, Zwischenberichte erzeugen). Siehe [Rollen](#rollen). |
| `BACKUP_AGE_RECIPIENT` | *(leer)* | Öffentlicher age-Schlüssel (`age1…`), an den `backup.sh` den Datenbank-Dump verschlüsselt. |
| `BSENTINEL_DEFAULT_TIMEZONE` | `Europe/Berlin` | Zeitzone für Anzeigeformatierung und Ruhezeiten-Berechnung. |
| `BSENTINEL_SYNC_INTERVAL_MINUTES` | `60` | Intervall in Minuten für die automatische Hintergrund-Synchronisation. |
| `BSENTINEL_API_TIMEOUT` | `60` | Timeout in Sekunden für Proxmox/PBS-API-Anfragen. |
| `BSENTINEL_DEBUG` | `false` | Debug-Logging aktivieren (`true` / `false`). |
| `BSENTINEL_INSECURE_SSL` | `false` | **Nicht mehr nötig, auch nicht bei selbstsignierten Zertifikaten** (siehe [TLS-Zertifikate von PVE und PBS](#tls-zertifikate-von-pve-und-pbs)). Auf `true` gesetzt, wird ein geändertes Zertifikat nur gemeldet statt abgelehnt – gedacht für die Umstellung, danach entfernen. |
| `BSENTINEL_BRAND_LOGO_LIGHT_URL` | *(leer = kein Logo)* | Logo-URL für helles Design. Erscheint auch im Kopf des Wochenberichts (SVG wird dafür in PNG umgewandelt und eingebettet; relative URLs außerhalb von `/static/` brauchen `APP_URL`). |
| `BSENTINEL_BRAND_LOGO_DARK_URL` | *(leer = kein Logo)* | Logo-URL für dunkles Design. |
| `BSENTINEL_BRAND_FONT_URL` | *(leer = Systemschrift)* | Schrift des PDF-Berichts: URL mit `{weight}`, das durch `Regular`, `Medium`, `SemiBold` und `Bold` ersetzt wird, z. B. `https://example.com/fonts/Marke-{weight}.woff2`. Die Dateien werden beim Erzeugen geladen und eingebettet; fehlen sie, nimmt der Bericht eine Systemschrift. |
| `BSENTINEL_LOGOUT_URL` | `/oauth2/sign_out` | Logout-Weiterleitungs-URL. |
| `FOOTER_LINKS` | *(leer)* | Footer-Links. Format: `Label1\|URL1,Label2\|URL2` |
| `COPYRIGHT_TEXT` | *(leer)* | Copyright-Text in der Fußzeile (z.B. `© 2026 Ihre Firma`). |
| `BSENTINEL_REPORT_DIR` | `/reports` | Pfad für generierte PDF/JSON-Berichte. |
| `BSENTINEL_REPORT_LANGUAGE` | `de` | Serverseitige Sprache (`de` oder `en`) für alles, was ohne Browser entsteht: PDF-Berichte, Gotify-/E-Mail-Benachrichtigungen und Sync-Logs. Die Weboberfläche folgt stattdessen der Sprachwahl des jeweiligen Nutzers. Andere Werte fallen auf `de` zurück. |
| `BSENTINEL_BACKUP_DAY_OFFSET_HOURS` | `12` | Verschiebung der "Backup-Tag"-Grenze in der Sparkline. Lange Jobs, deren letzte VMs erst am nächsten Morgen fertig werden, zählen für den Abend, an dem der Job startete. `0` = echter Mitternachtswechsel. |

`BSENTINEL_DATA_DIR` (im `Dockerfile` auf `/data` gesetzt) wird von der Anwendung nicht gelesen; `./data` wird eingebunden, derzeit aber nicht genutzt.

### OAuth2-Proxy (`oauth2-proxy.env`)

| Variable | Standard | Beschreibung |
|----------|----------|--------------|
| `OAUTH2_PROXY_PROVIDER` | `oidc` | OAuth2-Provider-Typ. Häufige Werte: `oidc`, `keycloak-oidc`, `google`, `github`. |
| `OAUTH2_PROXY_CLIENT_ID` | *(keiner)* | **Pflicht.** Client-ID vom Identity Provider. |
| `OAUTH2_PROXY_CLIENT_SECRET` | *(keiner)* | **Pflicht.** Client-Secret vom Identity Provider. |
| `OAUTH2_PROXY_OIDC_ISSUER_URL` | *(keiner)* | **Pflicht.** OIDC-Issuer-URL (z. B. `https://keycloak.example.com/realms/your-realm`). |
| `OAUTH2_PROXY_REDIRECT_URL` | *(keiner)* | **Pflicht.** OAuth2-Callback-URL: `https://<ihre-domain>/oauth2/callback`. |
| `OAUTH2_PROXY_COOKIE_SECRET` | *(keiner)* | **Pflicht.** Zufalls-Secret für Session-Cookies. Generieren mit: `python -c "import secrets; print(secrets.token_hex(16))"` |
| `OAUTH2_PROXY_COOKIE_DOMAINS` | *(keiner)* | Ihre Anwendungsdomain (z. B. `backup-sentinel.example.com`). |
| `OAUTH2_PROXY_WHITELIST_DOMAINS` | *(keiner)* | Erlaubte Redirect-Domains. Typischerweise identisch mit `COOKIE_DOMAINS`. |
| `OAUTH2_PROXY_SESSION_STORE_TYPE` | `redis` | Session-Store-Typ. Verwendet eine geteilte Valkey/Redis-Instanz. |
| `OAUTH2_PROXY_REDIS_CONNECTION_URL` | `redis://valkey:6379/0` | Redis/Valkey-Verbindungs-URL für Session-Storage. |
| `OAUTH2_PROXY_SCOPE` | `openid profile email` | Anzufordernde OIDC-Scopes. |
| `OAUTH2_PROXY_EMAIL_DOMAINS` | `*` | Erlaubte E-Mail-Domains. `*` für alle. |
| `OAUTH2_PROXY_PASS_USER_HEADERS` | `true` | Authentifizierte Benutzerinformationen als Header an Upstream weiterleiten. |
| `OAUTH2_PROXY_SET_XAUTHREQUEST` | `true` | X-Auth-Request-Header setzen. |

---

## OAuth2-Proxy-Konfiguration

Backup Sentinel delegiert die Authentifizierung vollständig an [OAuth2-Proxy](https://oauth2-proxy.github.io/oauth2-proxy/). Der Proxy sitzt vor der FastAPI-Anwendung und übernimmt den OIDC-Login-Flow.

### Provider-Konfiguration

**Keycloak / Generisches OIDC:**

```env
OAUTH2_PROXY_PROVIDER=oidc
OAUTH2_PROXY_OIDC_ISSUER_URL=https://keycloak.example.com/realms/your-realm
OAUTH2_PROXY_CLIENT_ID=backup-sentinel
OAUTH2_PROXY_CLIENT_SECRET=your-client-secret
OAUTH2_PROXY_REDIRECT_URL=https://backup-sentinel.example.com/oauth2/callback
```

**Azure Entra ID:**

```env
OAUTH2_PROXY_PROVIDER=oidc
OAUTH2_PROXY_OIDC_ISSUER_URL=https://login.microsoftonline.com/<tenant-id>/v2.0
OAUTH2_PROXY_CLIENT_ID=your-app-id
OAUTH2_PROXY_CLIENT_SECRET=your-client-secret
OAUTH2_PROXY_REDIRECT_URL=https://backup-sentinel.example.com/oauth2/callback
```

### Session-Store

OAuth2-Proxy verwendet einen Redis-kompatiblen Session-Store (Valkey), um Sessions über Container-Neustarts hinweg zu persistieren. Die Standardkonfiguration erwartet einen geteilten Valkey-Container, erreichbar über das Docker-Netzwerk `shared-valkey`:

```env
OAUTH2_PROXY_SESSION_STORE_TYPE=redis
OAUTH2_PROXY_REDIS_CONNECTION_URL=redis://valkey:6379/0
```

### Ausgenommene Routen

Diese Routen sind von der Authentifizierung ausgenommen (`OAUTH2_PROXY_SKIP_AUTH_ROUTES` in `docker-compose.yml` und `oauth2-proxy.env.example`):

- `GET /healthz` und `GET /metrics` -- für das Monitoring (siehe [Monitoring](#monitoring)); bei Bedarf am Reverse Proxy einschränken.
- `GET /bootstrap/proxmox-agent.sh` und `GET /bootstrap/pbs-agent.sh` -- die Bootstrap-Skripte.
- `POST /api/bootstrap/finalize` und `POST /api/bootstrap/pbs-finalize` -- damit Proxmox-Nodes ohne Session zurückrufen können. Diese Aufrufe werden stattdessen gegen das Enrollment-Secret des Clusters geprüft; es gilt 24 Stunden. Die Secrets stehen im Anfragekörper, nicht in der URL.

### Rollen

Der OAuth2-Proxy entscheidet, wer sich anmelden darf; Backup Sentinel entscheidet, was ein angemeldeter Benutzer tun darf:

| Rolle | Darf |
|-------|------|
| Lesen | Alles ansehen, Berichte herunterladen. Jeder angemeldete Benutzer, der in keiner Liste steht. |
| Betrieb (`BSENTINEL_OPERATORS`) | Zusätzlich: Sync starten, Restore-Tests starten, abbrechen und umsortieren, manuelle Restore-Tests eintragen, Zwischenberichte erzeugen. |
| Admin (`BSENTINEL_ADMINS`) | Alles: Einstellungen (auch die Seite selbst), Cluster und PBS anlegen und löschen, Sollwerte und Intervalle ändern, archivierte Berichte löschen. |

Die Listen enthalten E-Mail-Adressen, Benutzernamen oder Gruppen, kommagetrennt, Groß-/Kleinschreibung egal, z. B. `BSENTINEL_ADMINS=it-admins,alice@example.com`. Der Benutzer kommt aus `X-Forwarded-Email`, `X-Forwarded-User` und `X-Forwarded-Preferred-Username`, Gruppen aus `X-Forwarded-Groups` – den Headern, die der OAuth2-Proxy selbst setzt; `X-Auth-Request-*`-Header werden nicht gelesen. Für Gruppen muss der OAuth2-Proxy sie vom IdP erhalten (Scope bzw. `OAUTH2_PROXY_OIDC_GROUPS_CLAIM`; Entra ID liefert Gruppen-IDs). Sind **beide Listen leer**, gibt es keine Rollen und jeder angemeldete Benutzer ist Admin. Jede ändernde Route, die nicht ausdrücklich dem Betrieb erlaubt ist, verlangt Admin.

---

### Einstellungen des Backup-Conductors

Auf der Clusterseite stellen Admins den Backup-Conductor ein (Box *Ablauf*, eine Spalte und eine Auswahlleiste in der Gäste-Tabelle, ein Zahnrad an jedem Datastore eines registrierten PBS im Schaubild). In dieser Stufe wird nichts gestartet; `mode` kennt nur `off` und `dry_run`. Die Einstellungen brauchen keine zusätzlichen Rechte auf PVE oder PBS (dort wird nichts geschrieben; die Storage-Konfiguration, die der Sync ohnehin liest, wird jetzt vollständig aufbewahrt) und liegen in der Datenbank: `pve_storages` (jeder Storage des Clusters: Typ, Inhalt, Node-Beschränkung, shared, deaktiviert; bei jedem erfolgreichen Lesen ersetzt, bei einem gescheiterten Lesen behalten), `conductor_cluster`, `conductor_node`, die `c_*`-Spalten von `vm_policies`, `conductor_datastore`, `conductor_namespace`, `conductor_route` und `conductor_pbs`. Datastores, Namespaces und Routen sind über den PBS-Host (`pbs_host`: der kleingeschriebene Host der API-URL) benannt, ein PBS, den mehrere Cluster registrieren, hat also nur einen Satz Einstellungen.

Alle Routen ändern Zustand und sind deshalb nur für Admins (Viewer und Operator bekommen 403): `POST /clusters/<slug>/conductor/{cluster,guests,apply-proposal}`, `POST /conductor/datastore`, `POST /conductor/route/<id>`. Die Werte werden geprüft (Ziele müssen PBS-Storages des Clusters sein, Zeiten `HH:MM`, GC-Intervall 1 bis 30 Tage (der Observer liest 35 Tage Task-Verlauf; ein gespeicherter größerer Wert wird als 30 gelesen), Verify-Wiederholung 1 bis 365 Tage, Aufbewahrung nur `keep-*` von 0 bis 999, Limit eine PBS-Bytegröße wie `50MiB`; alles andere ergibt 400), und jede Änderung steht als `conductor.cluster`, `conductor.guests`, `conductor.apply_proposal`, `conductor.datastore` oder `conductor.route` im Audit-Log. Das Weiterleitungsziel der Datastore- und Routen-Formulare (`next`) muss ein Pfad auf diesem Server sein; sein Fragment bleibt nur erhalten, wenn es einen Reiter der Clusterseite nennt (`#overview`, `#run`), und die Cluster-Routen leiten in den Reiter, zu dem sie gehören (`cluster` und `apply-proposal` nach `#run`, `guests` nach `#overview`).

Das Gast-Formular sendet `target` (`default`, `none` oder `storage:<Name>`) und `offsite` (`default`, `none` oder `route:<id>`) als einzelne Auswahlen neben `cadence`, `fleecing` und `retention_change` mit den `keep-*`-Feldern; gesetzt wird nur, was gesendet wurde. Fleecing (`default_fleecing` im Cluster-Formular, `node_fleecing.<Node>` je Node, `fleecing` je Gast) muss `off`, `default` (nur Node und Gast) oder ein Kandidat sein: ein Storage aus `pve_storages`, dessen Inhalt `images` enthält, der nicht vom Typ `pbs` und nicht deaktiviert ist (für einen Node: auf diesen Node beschränkt oder unbeschränkt). Ein Wert, der gerade gespeichert ist und den Cluster inzwischen verlassen hat, darf unverändert zurückgesendet werden. Die Offsite-Routen der Pull-Sync-Jobs werden am Ende jedes Syncs gespeichert (`conductor_route`; selbst bearbeitete Zeitfenster, Zyklus und Limit bleiben), die Auswahlen bieten sie also ohne *Aus Jobs übernehmen* an; dieser Knopf füllt außerdem die noch nicht gesetzten Standards (Route, Fleecing, Fleecing je Node).

**Vererbte Ablauf-Standards.** Jeder Wert, den die Conductor-Einstellungen leer lassen, wird geerbt: Gast → Namespace → PBS → App-Standard → eingebaute Konstante (Aufbewahrung); Datastore → PBS → App → eingebaut (GC-Intervall, Verify-Wiederholung); Cluster → App → eingebaut (Startzeit, Nachtende, Wochentag); Route → App → eingebaut (Zeitfenster, Zyklusbeginn); PBS → App → eingebaut (Pulls je Richtung). Die Kette ist einmal implementiert, als reine Funktionen über schon geladene Zeilen (`app/services/conductor/settings.py`: `resolve_retention_sourced`, `resolve_value`, …), die den Wert und seine Quelle liefern (`guest`, `namespace`, `own`, `pbs`, `app`, `builtin`); Clusterseite, Dialoge und Observer (jede Minute live gelesen) benutzen sie alle. Die eingebauten Konstanten stehen nur dort. Gespeichertes NULL heißt *erben*: `conductor_cluster.start_time`, `night_end`, `weekly_day`, `conductor_datastore.gc_interval_days`, `verify_recheck_days`, `conductor_pbs.pulls_per_direction` sowie `windows` und `cycle_start` der Route sind nullbar; `conductor_pbs` hat `gc_interval_days`, `verify_recheck_days`, `retention_daily`, `retention_weekly` und `retention_offsite` dazubekommen (additiv). Die Migration 24 setzt eine gespeicherte Zahl, die der eingebauten gleicht (18:30, 07:00, Freitag, 7 Tage, 30 Tage, ein Pull), auf NULL und lässt jede andere Zahl stehen; kein wirksamer Wert ändert sich. Die App-Standards sind `conductor.*`-Schlüssel im Speicher der App-Einstellungen (`conductor.retention_daily|weekly|offsite`, `gc_interval_days`, `verify_recheck_days`, `start_time`, `night_end`, `weekly_day`, `windows`, `cycle_start`, `pulls_per_direction`; JSON für die strukturierten; ein fehlender oder unlesbarer Schlüssel heißt: eingebaute Konstante) und werden von `POST /settings/conductor/{retention,maintenance,day,sync}` geschrieben (nur Admins, geprüft wie die anderen Conductor-Werte, ein Audit-Eintrag je geändertem Schlüssel unter dessen Namen; `reset=1` entfernt die Schlüssel der Gruppe). Weitere Routen nur für Admins: `POST /conductor/pbs` (Pulls 1 bis 8, GC 1 bis 30, Verify 1 bis 365, `pbs.<daily|weekly|offsite>.<keep-*>`; leere Felder speichern NULL; Audit `conductor.pbs`; der Host muss ein registrierter PBS sein) und `POST /conductor/retention` (die Aufbewahrungs-Raster des Reiters *Ablauf*: parallele `ns_host`, `ns_store`, `ns` und `ret.<Index>.<daily|weekly|offsite>.<keep-*>`; Audit `conductor.retention`). Das Datastore-Formular speichert seine Namespaces über dieselbe Funktion und darf nur Namespaces des eigenen Datastores senden. Eine Offsite-Zeile steht in `retention_daily` und `retention_weekly` des Namespaces. Das Routen-Formular sendet `inherit_windows=1` für „keine eigenen Zeitfenster“; ein leerer Zyklus erbt.

#### Was der Trockenlauf liest und speichert

Solange ein Cluster oder ein Datastore auf `dry_run` steht, beobachtet und plant die Conductor-Schleife (erste Runde 15 s nach dem Start, danach alle 60 s, im Prozess der Anwendung); steht nichts auf `dry_run`, kostet eine Runde eine Abfrage und keinen API-Aufruf. Die Runde liest nur (GET): je physischem PBS eine Aufgabenliste (`/nodes/localhost/tasks?running=1`, alle laufenden Aufgaben samt Restores und Pulls) und einmal pro Stunde je Verbindung `/access/permissions?path=/system/tasks`; je Cluster im Trockenlauf die laufenden Backups seiner Online-Nodes (der Cache, den die Cluster-Seite mitbenutzt, 20 s) und einmal `/cluster/tasks` für die letzten Start- und Stopp-Aufgaben der Gäste. Ein PBS oder Node, der sich nicht lesen lässt, wird 5 Minuten übersprungen, einmal beim Ausfall und einmal bei der Rückkehr geloggt, und was er hält, gilt als unbekannt: dafür wird nichts geplant. **Nötige Leserechte:** Um alle Aufgaben eines PBS zu sehen, braucht der Token `Sys.Audit` auf `/system/tasks` (die Rolle `Audit` auf `/`, wie für die bisherigen Lesezugriffe); ohne sie werden die Datastores dieses PBS nicht geplant, und der Kasten sagt das. Auf PVE genügen die Leserechte des bestehenden Tokens. Alles andere kommt aus der Datenbank, die der Sync füllt.

Was aufgezeichnet wird: die Tabelle `conductor_decisions` (was gestartet oder abgebrochen würde: Zeit, Cluster, PBS-Host, Datastore, Namespace, Gruppe, Node, Art, Schlüssel des Grundes, virtueller Start und geschätztes Ende, Abbruchzeit, Quelle eines Syncs; additiv, beim Start angelegt). Die Zeilen bleiben 14 Tage (ältere löscht die Schleife). `conductor_cluster` und `conductor_datastore` haben die neue Spalte `dry_run_since` (wann der Schalter auf `dry_run` ging; der Kasten sagt *Zeichnet seit … auf*; früher gesetzte Schalter greifen auf die erste aufgezeichnete Entscheidung zurück). Der Kasten und seine Entscheidungstabelle lesen nur diese Tabellen und das Diagramm; allein was die letzte Runde nicht lesen konnte und welche Datastores noch auf ihren Verify-Status warten, kommt aus dem Speicher, dieser Teil ist nach einem Neustart bis zur nächsten Minute leer. `GET /clusters/<slug>/conductor/run-fragment` liefert den Kasten allein (jede angemeldete Rolle, nur lesend, `204`, solange nichts im Trockenlauf ist); der Reiter *Ablauf* fragt ihn höchstens einmal pro Minute ab, solange er offen und sichtbar ist. Die Startseite braucht eine gruppierte Abfrage für alle Cluster.

Die Verifikation wird je PBS gezählt: Ein per Pull auf einen anderen PBS kopierter Snapshot trägt zwar die Verify-Markierung der Quelle, gilt auf der Offsite-Seite aber erst als verifiziert, nachdem dort ein Verify lief (der im Manifest genannte Verify-Task muss auf dem eigenen Node dieses PBS gelaufen sein). Weil der Sync die Verifikation jeder Kopie speichert (Spalten `finished`, `verify_state`, `verify_upid`, `encrypted`, `verify_listed` von `pbs_snapshots`; additive Migrationen), gibt es nach dem Update für eine Gruppe keine Verify-Entscheidung, bis der nächste Sync ihres PBS die Verifikation gelistet hat (der Kasten sagt *Verify-Status noch nicht eingelesen*). Solange ein Trockenlauf an ist, trägt der Eintrag *Backup* in der Navigation einen kleinen Ring (`conductor-dry_run`).

#### Bereitschaftsprüfung (nur lesend)

Der Reiter *Ablauf* des Clusters hat unter dem Trockenlauf-Kasten (nur für Admins) die Checkliste *Bereitschaft*. `GET /clusters/<slug>/conductor/readiness-fragment` liefert sie allein (Rolle `admin`, sonst `403`; `?fresh=1` umgeht den Cache); der Reiter lädt sie beim Öffnen, die Taste *Erneut prüfen* fragt neu. Sie liest nur (GET, je Abfrage 6 s Zeitlimit, ohne Wiederholung; ein Server, der gar nicht antwortet, wird in einem Durchlauf nur einmal gefragt), speichert nichts und wird je Cluster und Sprache 60 s im Prozess zwischengespeichert. Jede Prüfung steht für sich: schlägt eine Abfrage fehl, ist genau diese Zeile *Unbekannt* mit dem Grund, nie die ganze Liste. Gelesen wird, je Prüfung (nötiges Recht in Klammern):

- *Für den Trockenlauf:* (1) jedes PBS des Diagramms und der Offsite-Routen: `/version` mit dem eigenen Token (*Fehlt*, wenn keine Registrierung antwortet); (2) alle Aufgaben lesbar: `/access/permissions?path=/system/tasks` je Registrierung (`Sys.Audit` auf `/system/tasks`, die Rolle `Audit` auf `/`; ohne sie plant der Trockenlauf die Datastores dieses PBS nicht); (3) die laufenden Backups auf jedem Online-Node (`/nodes/<node>/tasks`, derselbe Zwischenspeicher wie die Cluster-Seite; ein nicht lesbarer Node gilt dem Planer als offline); (4) jeder Gast hat ein Ziel oder *kein Backup* (aus der Datenbank; bis zu 10 Gäste mit Problem werden genannt, dann *+N*); (5) Betriebsart von Cluster und Datastores des Diagramms (bereit, wenn alle im Trockenlauf sind); (6) ob der Verify-Stand der Snapshots seit dem Update gelistet ist (Merker der letzten Beobachtung; *Unbekannt*, bis der nächste Sync ihn gelistet hat).
- *Für den aktiven Betrieb (später):* (7) `/version` von PVE (mindestens 8.2, Fleecing) und je PBS (mindestens 3.4, Pull nur verifiziert / nur verschlüsselt); (8) `/access/permissions?path=…` des PVE-Tokens für `VM.Backup` auf `/vms`, `Sys.Modify` auf `/`, `Datastore.AllocateSpace` und `Datastore.Allocate` auf den PBS-Storages (`/storage/<id>`), `Datastore.AllocateSpace` auf den genutzten Fleecing-Storages; (9) `/access/permissions?path=/datastore/<store>` des PBS-Tokens für `Datastore.Modify` und `Datastore.Verify` je Datastore des Diagramms, beim ziehenden PBS zusätzlich `Datastore.Backup` auf dem Ziel und `Remote.Read` auf `/remote/<remote>/<Quell-Datastore>` (der Namespace wird nicht einzeln geprüft); (10) `/storage` von PVE: PBS-Storages mit `prune-backups` außer `keep-all=1` oder mit dem alten `maxfiles` größer 0 (sie lassen einzelne Gast-Backups scheitern, sobald die Grenze erreicht ist); (11) je Offsite-Route `/config/remote` des ziehenden PBS (der Remote besteht) und der Besitzer der ersten Backup-Gruppe eines Gasts dieses Clusters im Ziel (`/admin/datastore/<store>/groups`) im Vergleich mit Sentinels Token: gehört sie dem Token, ist es *Bereit*, sonst *Unbekannt* mit dem Besitzer im Text (eine Tatsache für die Etappe, die den Pull einrichtet, kein Fehler; gibt es noch keine Gruppe, ebenfalls *Unbekannt*); (12) die gespeicherte Job-Inventur: aktivierte PVE-Backup-Jobs, PBS-Sync-, Prune-, Verify-Jobs und GC-Zeitpläne (heute erwartet, rein zur Information; sie werden beim Umschalten deaktiviert); (13) *Fremde Aufgaben der Datenspeicher*: aus derselben Job-Inventur je Datastore im Trockenlauf oder aktiv die aktivierten PBS-Prune- und Verify-Jobs mit Zeitplan und der GC-Zeitplan, deren Kommentar Sentinels Kennzeichnung `backup-sentinel` nicht enthält (ein Job ohne Zeitplan startet nie von selbst und zählt nicht). Trockenlauf: nur Information; aktiv: *Fehlt*. Ohne Datastore im Trockenlauf oder aktiv steht eine Informationszeile. Informationszeilen zählen in der Zusammenfassung „N von M bereit“ nicht mit.

Die Rechte werden je Datastore-Pfad (`/datastore/<store>`, `/remote/<remote>/<store>`, `/storage/<id>`) geprüft, nicht je Namespace: Ein auf einen Namespace beschränktes Recht wird dort nicht erkannt. `/access/permissions` liefert je Recht nur das Weitergabe-Bit; ein aufgeführtes Recht gilt als vergeben, auch mit Wert 0. Die Aufbewahrungsgrenze (Prüfung 10) wird je PBS-Storage aus `GET /storage/<id>` gelesen, nicht aus der Liste. Die Prüfungen laufen parallel (6 Threads, je Server nur eine Abfrage gleichzeitig) unter einer Gesamtfrist von 20 s; was dann nicht fertig ist, steht als *Unbekannt* (*Zeitüberschreitung*), und ein PBS, der nicht antwortet, gilt für den ganzen Durchlauf als aus (je physischem Host). Gleichzeitige Aufrufe teilen eine Berechnung. Ein PBS, das im Diagramm steht, aber in Sentinel nicht registriert ist, wird einmal als Hinweis genannt und in keiner anderen Prüfung berücksichtigt; die Betriebsart (5) ist nur ein Hinweis mit Zählung. Fehlertexte werden übersetzt (Name nicht auflösbar, Verbindung abgelehnt, Zeitüberschreitung, Zertifikat, Token); der Originaltext steht im Tooltip. Der Verify-Stand (6) ist *Unbekannt*, bis die Beobachtung seit dem Start eine Runde für den Cluster beendet hat. Die Rechte-Zeilen nennen jedes fehlende Recht mit Pfad. Die heutigen Bootstrap-Skripte vergeben nur Leserechte (PVE: `PVEAuditor` plus `VM.Backup`, `Datastore.AllocateSpace`; PBS: `Audit`, `RemoteAudit`, `DatastoreReader`), deshalb zeigen die Zeilen für den aktiven Betrieb vor Etappe 2 *Fehlt*; den Dirigent-Modus der Skripte gibt es noch nicht (die Zeilen sagen das).

#### Wartungsstatus je PBS (nur lesend)

Im Schaubild *Backup-Ziele und Replikation* trägt jeder registrierte PBS eine Marke (*Frei*, *Beschäftigt*, *Nicht unterbrechen*, *Nicht lesbar*; Tooltip und Dialog *Wartungsstatus – <PBS>*). Sie wird aus der Beobachtung und dem echten Plan der letzten Runde der Conductor-Schleife gebildet, nie aus einer neuen Abfrage beim Laden der Seite, ist für jede angemeldete Rolle sichtbar und fehlt, solange kein Cluster und kein Datastore im Trockenlauf ist oder die letzte Runde älter als 5 Minuten ist. Rot: ein Sync (auch einer, bei dem ein anderer PBS von diesem zieht), eine GC oder ein Restore; gelb: nur ein Verify einer Gruppe, ein Prune oder ein Backup; grün: nichts läuft und nichts steht innerhalb einer Stunde an; grau: die letzte Runde konnte die Datastores des PBS nicht lesen. Sie kennt nicht, was die eigenen Zeitpläne des PBS oder die Jobs von PVE später starten. Dafür liest die Runde je PBS zwei weitere Dinge, nur lesend (GET): die Datastore-Konfiguration (Wartungsmodus) und den GC-Status. Die PBS-Aufrufe, die Etappe 2 später braucht, stehen in `docs/conductor-pbs-api.md`.

## Cluster-Onboarding

### PVE-Cluster

1. Öffnen Sie die Einstellungsseite in der Backup-Sentinel-Oberfläche.
2. Geben Sie einen Namen und die PVE-API-URL ein, dann klicken Sie auf **Cluster vorbereiten**.
3. Kopieren Sie den angezeigten Bootstrap-Befehl und führen Sie ihn auf **einem beliebigen Node** des Proxmox-Clusters aus:

```bash
bash <(curl -fsSL https://backup-sentinel.example.com/bootstrap/proxmox-agent.sh) \
  --server-url https://backup-sentinel.example.com \
  --cluster-slug pve-prod \
  --enrollment-secret <einmal-secret>
```

Das Skript wird:
- Den Benutzer `backup-sentinel@pve` (falls nicht vorhanden) und den API-Token `<cluster-slug>-collector` anlegen (ein vorhandener wird ersetzt).
- Die Rolle `PVEAuditor` auf `/` und die eigene Rolle `BackupSentinelBackupList` (`Datastore.AllocateSpace`, `VM.Backup`, `VM.Config.Disk`) auf `/` zuweisen (Begründung unter [Voraussetzungen](#voraussetzungen)).
- Den Token an die Backup-Sentinel-API zurücksenden, um die Registrierung abzuschließen.

4. Nach Abschluss des Bootstraps erscheint der Cluster in der Oberfläche und die erste Synchronisation startet automatisch.

### PBS-Verbindung

1. Suchen Sie auf der Einstellungsseite den Cluster und klicken Sie auf **PBS hinzufügen**.
2. Kopieren Sie den angezeigten Bootstrap-Befehl. Einzugeben ist nichts: Name und API-URL ermittelt das Skript selbst.
3. Führen Sie ihn auf dem PBS-Host als root aus:

```bash
bash <(curl -fsSL https://backup-sentinel.example.com/bootstrap/pbs-agent.sh) \
  --server-url https://backup-sentinel.example.com \
  --cluster-slug pve-prod \
  --enrollment-secret <einmal-secret>
```

Der Befehl gilt 24 Stunden. Danach zeigt die Einstellungsseite statt des Befehls die Schaltfläche **Neuen Befehl erzeugen**; der alte Befehl wird damit sofort ungültig.

Das Skript legt den Benutzer `backup-sentinel@pbs` und den API-Token `<cluster-slug>-collector` an, gibt beiden die lesenden Rollen `Audit` auf `/`, `RemoteAudit` auf `/remote` und `DatastoreReader` auf `/datastore` (siehe [Voraussetzungen](#voraussetzungen)) und registriert die Verbindung. Als PBS-Name dient der kurze Hostname, als API-URL `https://<fqdn>:8007`. Optionale Parameter:

- `--api-url URL` -- diese API-URL statt `https://<fqdn>:8007` verwenden, z. B. wenn Backup Sentinel den PBS unter einem anderen Namen erreicht.
- `--namespace NS` -- die Verbindung auf diesen Namespace samt Unter-Namespaces beschränken (z. B. das Ziel eines Pull-Syncs); ohne ihn wird nur der Root-Namespace gelesen. Ein erneuter Lauf ohne `--namespace` behält den in der Oberfläche gesetzten Namespace.

**Platzbedarf je Gast.** Ein Klick auf den Ring eines Datastores im Backup-Diagramm listet die Gäste mit Sicherungen dort, und was ihre Sicherungen belegen. PBS kennt dafür keine Zahl (Chunks werden zwischen allen Sicherungen eines Datastores geteilt), deshalb zählt Backup Sentinel die Chunks selbst: Es lädt die Index-Dateien jedes Snapshots (`.fidx`/`.didx`, rund 800 KB je 100 GB Disk) einmal herunter, rund 1 GB je PBS und Sync, die Gäste mit den kleinsten Index-Dateien zuerst, und merkt sich je Gast, welche Chunks seine Snapshots benutzen. „Belegt“ sind alle Chunks, die die Sicherungen eines Gasts brauchen. Über der Liste stehen Größe, Belegung und freier Platz des Datastores, daneben ein Kreis der ganzen Größe in ihren Teilen (die größten Gäste, die übrigen, sonstige Belegung, frei) mit dem belegten Anteil in Prozent in der Mitte; die Liste endet mit der gezählten Summe, jeder Chunk einmal. Ein Teil unter dem Mauszeiger markiert seine Zeilen. Die Anzahl der Chunks ist exakt; die Größe ist die Anzahl mal dem mittleren Chunk auf der Platte laut letzter Garbage Collection des Datastores (vor der ersten: 4 MiB je Chunk, unkomprimiert) und nie mehr, als der Datastore belegt: Läge die Schätzung darüber, gilt je Chunk die Belegung geteilt durch die gezählten Chunks. Chunks werden nicht gelesen. Für den Download der Index-Dateien reicht `Audit` nicht: Benutzer und Token brauchen die Rolle `DatastoreReader` auf dem Datastore, z. B. `proxmox-backup-manager acl update /datastore DatastoreReader --auth-id 'backup-sentinel@pbs'` und dasselbe mit `--auth-id 'backup-sentinel@pbs!<cluster-slug>-collector'`. Diese Rolle erlaubt auch, Backup-Inhalte herunterzuladen; bei clientseitig verschlüsselten Backups sind sie ohne den Schlüssel nicht lesbar, bei unverschlüsselten ist das vor der Vergabe abzuwägen. Das Bootstrap-Skript vergibt sie seit v3.29.1; auf einem früher eingerichteten PBS das Skript erneut ausführen oder die Rolle von Hand vergeben. Ohne die Rolle sagt die Liste das, alles andere läuft wie bisher.

Jeder Sync liest die Logs der noch nicht gesehenen Backup-Tasks (je ein kurzer API-Aufruf, höchstens 150 je PBS und Sync – ein neu registrierter PBS wird also über mehrere Syncs nachgeholt). Dabei wird keine Index-Datei und kein Chunk gelesen: Der Speicher hinter dem Datastore merkt davon nichts.

---

## Erscheinungsbild

Standard ist die neutrale Vorlage: Schiefer `#1E293B` (Kopfzeile, Text), Blau `#2563EB` (wichtigste Aktion pro Seite), Petrol `#0D9488` (laufende Backups) und ein heller Grauton `#F5F7FA` als Hintergrund. Der Dark Mode wird aus der Primärfarbe abgeleitet.

Unter **Einstellungen → Erscheinungsbild** lassen sich anpassen:

- **Vorlage:** *Neutral*.
- **Vier Grundfarben:** Primärfarbe, Akzent (Hauptaktion), Hintergrund und laufende Backups. Alle übrigen Töne (zarte Flächen, Rahmen, Dark Mode) werden daraus berechnet. Eine Vorschau zeigt die Wirkung vor dem Speichern.
- **Kontrastprüfung:** Beim Speichern wird nach WCAG geprüft (Text ≥ 4,5:1, laufende Backups ≥ 3:1). Bei schlechter Lesbarkeit erscheint eine Warnung mit dem gemessenen Wert; gespeichert wird trotzdem.
- **Eigenes CSS:** wird nach den Farben eingebunden – für alles, was die vier Grundfarben nicht abdecken, z. B. eigene Rahmen- oder Dark-Mode-Töne (`html[data-theme="dark"] { --bg: …; }`). Höchstens 20 000 Zeichen, ohne `</`. Gilt für die Oberfläche, nicht für den PDF-Report.
- **Auf Vorlage zurücksetzen** entfernt die eigenen Farben; das eigene CSS bleibt.

Änderungen landen im Einstellungs-Audit. Der PDF-Report übernimmt Primär-, Akzent- und Laufend-Farbe.

**Schrift:** die Systemschrift des Geräts (macOS/iOS: San Francisco, Windows: Segoe UI, Android: Roboto). Es wird keine Schrift geladen, daher springt beim Laden nichts.

---

## Datenbank-Verwaltung

### Sicherung

Die PostgreSQL-Daten liegen im Volume `./postgres`. Für ein logisches Backup:

```bash
docker compose exec postgres pg_dump -U backup_reports backup_reports > backup_$(date +%Y%m%d).sql
```

Alternativ `./backup.sh` im Repository-Hauptverzeichnis ausführen (z. B. täglich per Cron). Es liest `DB_USER` aus der `.env`, schreibt einen `pg_dumpall` der gesamten PostgreSQL-Instanz nach `./backup/<JJJJ-MM-TT>.gz` und behält die drei jüngsten Dumps. Mit `BACKUP_AGE_RECIPIENT` in der `.env` (öffentlicher [age](https://age-encryption.org)-Schlüssel, `age` muss installiert sein) wird der Dump an diesen Schlüssel verschlüsselt (`<JJJJ-MM-TT>.gz.age`); der private Schlüssel gehört nicht auf diesen Server. Ohne die Variable bleibt der Dump unverschlüsselt – das genügt, wenn das Verzeichnis von einem Werkzeug vom Host kopiert wird, das selbst verschlüsselt (z. B. restic). Den Dump in jedem Fall auf einen anderen Host kopieren. Als `pg_dumpall` enthält er alle Datenbanken und Rollen; zurückspielen in eine frische Instanz (siehe [Zurücksetzen](#zurücksetzen), Anwendung gestoppt) mit `gunzip -c backup/<datum>.gz | docker compose exec -T postgres psql -U backup_reports postgres`.

### Wiederherstellung

```bash
# Anwendung stoppen, um Schreibzugriffe zu verhindern
docker compose stop backup-sentinel

# Wiederherstellen
docker compose exec -T postgres psql -U backup_reports backup_reports < backup_20260401.sql

# Neustarten
docker compose up -d backup-sentinel
```

### Zurücksetzen

Um mit einer frischen Datenbank zu beginnen, entfernen Sie das Volume und starten neu:

```bash
docker compose down
rm -rf ./postgres
docker compose up -d
```

Die Anwendung erstellt alle Tabellen beim Start automatisch über `db.init_db()`.

---

## HTTPS / Reverse Proxy

Backup Sentinel erwartet einen Reverse Proxy für die TLS-Terminierung. Der OAuth2-Proxy-Container lauscht auf Port **4180** und sollte der öffentlich erreichbare Endpunkt sein.

### Nginx Proxy Manager

1. Neuen Proxy-Host erstellen, der auf den Container `oauth2-backup-sentinel` auf Port `4180` zeigt.
2. SSL mit einem Let's-Encrypt-Zertifikat aktivieren.
3. Sicherstellen, dass der Proxy-Host im Docker-Netzwerk `shared-npm` ist.

### Traefik (Labels)

```yaml
services:
  oauth2-backup-sentinel:
    labels:
      - "traefik.enable=true"
      - "traefik.http.routers.bsentinel.rule=Host(`backup-sentinel.example.com`)"
      - "traefik.http.routers.bsentinel.tls.certresolver=letsencrypt"
      - "traefik.http.services.bsentinel.loadbalancer.server.port=4180"
```

### Nginx (manuell)

```nginx
server {
    listen 443 ssl http2;
    server_name backup-sentinel.example.com;

    ssl_certificate     /etc/letsencrypt/live/backup-sentinel.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/backup-sentinel.example.com/privkey.pem;

    # OAuth2-Proxy vertraut diesen Headern - muessen vom Reverse Proxy gesetzt werden
    proxy_set_header Host              $host;
    proxy_set_header X-Real-IP         $remote_addr;
    proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Forwarded-Host  $host;

    # Sync-Log-Streams nicht puffern
    proxy_buffering off;
    proxy_read_timeout 300s;

    location / {
        proxy_pass http://127.0.0.1:4180;
    }
}
```

### Wichtige Header

OAuth2-Proxy setzt `OAUTH2_PROXY_REVERSE_PROXY=true`, sodass es `X-Forwarded-*`-Headern vom Reverse Proxy vertraut. Stellen Sie sicher, dass Ihr Reverse Proxy folgende Header setzt:

- `X-Forwarded-For`
- `X-Forwarded-Proto` (muss `https` sein)
- `X-Forwarded-Host`

### TLS-Zertifikate von PVE und PBS

Proxmox-Hosts liefern meist ein selbstsigniertes Zertifikat. Backup Sentinel schaltet die Prüfung dafür nicht ab, sondern merkt sich das Zertifikat – wie SSH einen Hostkey:

- Bürgt eine Zertifizierungsstelle des Systems für das Zertifikat (richtiger Name, nicht abgelaufen), gilt es ohne Weiteres. Der Host steht dann als „von einer Zertifizierungsstelle bestätigt“ in der Liste, mit dem Fingerabdruck dieses Zertifikats; Verlängerungen aktualisieren ihn von selbst. Liefert ein solcher Host später ein Zertifikat, für das **keine** Stelle bürgt, ist das ein geändertes Zertifikat (siehe unten) und kein erster Kontakt – sonst könnte jeder im Netzwerkpfad ein selbstsigniertes Zertifikat vorzeigen und den API-Token erhalten.
- Sonst wird sein SHA-256-Fingerabdruck beim ersten Kontakt je Host und Port gemerkt. Stimmt er mit dem überein, den das Bootstrap-Skript auf dem Host selbst gelesen hat, steht als Herkunft „vom Bootstrap-Skript bestätigt", sonst „beim ersten Kontakt".
- Danach wird nur noch dieses Zertifikat akzeptiert. Liefert der Host ein anderes, bricht die Verbindung ab, **bevor** ein API-Token gesendet wird; der Sync schlägt mit einer entsprechenden Meldung fehl.

Unter **Einstellungen → Cluster** trägt jeder PVE und PBS ein Schloss neben seinem Symbol (der Restore-Host unter **Restore-Server**, neben seinem API-Token): grün, sobald ein Zertifikat für ihn gemerkt ist, grau vor dem ersten Kontakt, rot, solange er ein anderes liefert. Beim Überfahren stehen Herkunft, Zeitpunkt und Fingerabdruck. Unter einem Host mit rotem Schloss steht eine Zeile mit dem neuen Fingerabdruck. Nach einer gewollten Erneuerung des Zertifikats diesen Fingerabdruck mit dem auf dem Host vergleichen (`pvenode cert info` bzw. `proxmox-backup-manager cert info`) und **Neues Zertifikat bestätigen**. Merken, Ändern, Bestätigen und Verwerfen stehen im Audit-Log.

**Umstellung von `BSENTINEL_INSECURE_SSL=true`:** Mit gesetzter Variable läuft alles weiter wie bisher, die Zertifikate werden aber schon gemerkt und Änderungen gemeldet. Zeigt die Liste alle Hosts ohne Meldung, die Variable entfernen und neu starten – ab dann wird abgelehnt. Zeigt ein Host ständig wechselnde Zertifikate, antworten unter seiner Adresse mehrere Nodes; dann die API-URL auf einen festen Node legen oder ein gemeinsames, von einer CA signiertes Zertifikat verwenden.

---

## GitLab-CI/CD-Deployment

Das Repository enthält eine `.gitlab-ci.yml` mit drei Stages.

### Pipeline-Stages

| Stage | Job |
|-------|-----|
| `lint` | `ruff check` und `ruff format --check` auf `app`, `tests` und `scripts`. |
| `test` | `pytest tests/` gegen einen `postgres:18`-Service. `BSENTINEL_DB_TESTS=1` ist gesetzt, daher laufen auch die Datenbank-Tests (die Tabellen leeren). |
| `test` (Job `audit`) | `pip-audit` prüft die Abhängigkeiten aus `requirements.txt` auf bekannte Schwachstellen. Der Job meldet, blockiert aber nicht. |
| `deploy` | Nur für Release-Tags `vX.Y.Z`: sendet einen `POST` an die URL jeder CI/CD-Variable, deren Name mit `DEPLOY_WEBHOOK` beginnt. Ein Push auf `main` ohne Tag deployt nichts. |

### Abgesicherte Deploy-Kette

Was auf den Server kommt, entscheidet `deploy.sh` auf dem Server – die Fassung des zuvor ausgerollten Release:

1. Es holt `main` und die Tags und nimmt den **neuesten Release-Tag** (`vX.Y.Z`) auf `main`.
2. Liegt auf dem Server die Datei `/etc/backup-sentinel/allowed_signers` (oder der Pfad in `DEPLOY_ALLOWED_SIGNERS`), wird das Release nur ausgerollt, wenn der Tag eine **gültige Signatur** eines dort eingetragenen Schlüssels trägt. Die Prüfung läuft, bevor irgendetwas vom neuen Stand ausgecheckt oder ausgeführt wird. Ohne die Datei wird nicht geprüft (Hinweis im Log).
3. Es baut das Image und tauscht erst danach die Container; schlägt der Build fehl, läuft die alte Version weiter.

In GitLab gehören dazu: `main` geschützt ohne Force-Push, Tags `v*` geschützt (nur Maintainer dürfen sie anlegen), `DEPLOY_WEBHOOK` als geschützte Variable.

**Signierte Releases einrichten** (einmalig): auf dem Entwicklerrechner `git config gpg.format ssh`, `git config user.signingkey ~/.ssh/id_ed25519.pub`, `git config tag.gpgSign true`; auf dem Server eine Zeile je berechtigter Person in `/etc/backup-sentinel/allowed_signers`: `<e-mail> ssh-ed25519 AAAA…` (der öffentliche Schlüssel). Die Datei liegt bewusst außerhalb des Repositorys: Wer nur Schreibrechte im Repository hat, kann sich nicht selbst eintragen.

### CI/CD-Variablen

Hinterlegen Sie eine oder mehrere Webhook-URLs unter **GitLab > Settings > CI/CD > Variables**:

| Variable | Beschreibung |
|----------|--------------|
| `DEPLOY_WEBHOOK` (oder `DEPLOY_WEBHOOK_<NAME>`) | URL, die das Deployment auf einem Server auslöst. Jede Variable wird einmal aufgerufen; schlägt ein Aufruf fehl, schlägt der Job fehl. |

Es gibt keine SSH-Verbindung und kein `SSH_KEY`, `DEPLOY_USER` oder `DEPLOY_HOST`. Was der Webhook auf dem Server tut, legen Sie selbst fest; typischerweise ruft er `deploy.sh` auf (siehe [Aktualisierung](#aktualisierung)).

### Version

Die Version steht fest in `APP_VERSION` in `app/config.py` (Format `vMAJOR.MINOR.PATCH`, z. B. `v2.41.12`) und entspricht `CHANGELOG.md` und den Git-Tags. Sie wird nicht aus dem Commit abgeleitet.

### GitHub Actions

Auf GitHub liegen in `.github/workflows/` `ci.yml` (Lint und Tests bei Push und Pull Requests auf `main`), `codeql.yml` (Code-Scanning) und `release.yml` (legt beim Push eines `v*.*.*`-Tags ein GitHub-Release mit den Notizen aus `CHANGELOG.md` an).

---

## Monitoring

### Health-Endpunkt

Die Anwendung stellt einen `/healthz`-Endpunkt bereit, der die Datenbank-Konnektivität prüft:

```bash
curl -s https://backup-sentinel.example.com/healthz
```

**Antworten:**

- `200 OK` mit `{"status": "ok", "version": "v2.41.12"}` -- Anwendung und Datenbank sind gesund; `version` ist das laufende Release (praktisch, um einen Deploy zu prüfen).
- `503 Service Unavailable` mit `{"status": "degraded", "version": "…", "database": "<fehler>"}` -- Datenbank nicht erreichbar.

### Docker Health Check

Der `backup-sentinel`-Container hat einen eingebauten Health Check, der `/healthz` alle 5 Sekunden abfragt. Verwenden Sie `docker compose ps`, um zu prüfen, ob der Container `healthy` ist.

### Prometheus-Metriken

Backup Sentinel stellt Prometheus-kompatible Metriken unter `/metrics` bereit (keine Authentifizierung erforderlich). Die Sync-Metriken betreffen nur den PVE-Sync; PBS-Syncs sind nicht enthalten.

Verfügbare Metriken:

- `backup_sentinel_cluster_sync_ok{cluster="..."}` -- Ob die letzte Synchronisation erfolgreich war (1/0)
- `backup_sentinel_cluster_sync_age_seconds{cluster="..."}` -- Sekunden seit der letzten Synchronisation
- `backup_sentinel_cluster_sync_failures_total{cluster="..."}` -- Aufeinanderfolgende fehlgeschlagene PVE-Syncs; beim nächsten erfolgreichen Sync wieder 0 (trotz des Namens kein stetig steigender Zähler)
- `backup_sentinel_vm_backup_severity_count{cluster="...",severity="..."}` -- VMs pro Schweregrad
- `backup_sentinel_unencrypted_backups_count{cluster="..."}` -- VMs mit unverschlüsselten Backups
- `backup_sentinel_restore_overdue_count{cluster="..."}` -- VMs mit überfälligen Restore-Tests

Ergänzen Sie in Ihrer Prometheus-Konfiguration unter `scrape_configs`:

```yaml
- job_name: backup-sentinel
  static_configs:
    - targets: ['backup-sentinel.example.com']
  metrics_path: /metrics
  scheme: https
```

### Logging

Standardmäßig protokolliert die Anwendung auf `INFO`-Level. Setzen Sie `BSENTINEL_DEBUG=true` für `DEBUG`-Level. Logs werden auf stdout geschrieben und können eingesehen werden mit:

```bash
docker compose logs -f backup-sentinel
```

Der OAuth2-Proxy-Container verwendet Dockers lokalen Logging-Treiber mit 10 MB / 3 Dateien Rotation.

---

## Aktualisierung

Um Backup Sentinel auf die neueste Version zu aktualisieren:

```bash
cd /pfad/zu/backup-sentinel
git pull
docker compose up -d --build
```

Oder verwenden Sie das mitgelieferte Deploy-Skript (als root):

```bash
DEPLOY_PATH=/pfad/zu/backup-sentinel ./deploy.sh
```

`DEPLOY_PATH` muss gesetzt sein. Das Skript führt `git fetch` und `git reset --hard origin/main` aus -- **lokale Änderungen an versionierten Dateien gehen verloren** --, danach `docker compose down`, `docker compose build --no-cache` und `docker compose up -d`. Von Git ignorierte Dateien wie `.env` bleiben erhalten.

Das Skript übergibt außerdem `data/` und `reports/` an den Benutzer, unter dem die Anwendung im Container läuft (UID/GID aus dem gebauten Image). Ohne diese Rechte kann z. B. der Monatsbericht nicht geschrieben werden („Permission denied“). Dafür muss es als root laufen; sonst gibt es eine Warnung aus. Wer manuell aktualisiert, gleicht die Rechte einmal selbst an: `chown -R 1000:1000 data reports`.

Die Anwendung führt Datenbank-Migrationen beim Start automatisch durch -- manuelle Migrationsschritte sind nicht erforderlich.

Ein laufender Restore-Test übersteht ein Update: Ein bereits gestarteter Restore läuft auf dem Restore-Host weiter und wird nach dem Neustart fortgesetzt. Ein Lauf, der beim Neustart noch vor dem Restore stand (Vorprüfung, Helper), wird verworfen und an seinem Platz neu in die Queue gestellt.

### Rollback

Falls ein Update Probleme verursacht:

```bash
git log --oneline -5          # vorherigen Commit finden
git checkout <commit-sha>     # auf diese Version wechseln
docker compose up -d --build  # mit der alten Version neu bauen
```

### Versionsprüfung

Die aktuelle Build-Version wird in der Fußzeile der Oberfläche angezeigt und kann auch über den Health-Endpunkt oder die Container-Logs beim Start geprüft werden. Das Format ist `vMAJOR.MINOR.PATCH` (z. B. `v2.41.10`), wie in `CHANGELOG.md` und den Git-Tags; `/healthz` liefert sie als `version`.


## Automatisierte Restore-Tests

Backup Sentinel kann einen Restore **nachweisen**, nicht nur dokumentieren. Dazu steuert es einen **dedizierten PVE-Restore-Scratch-Host** (Einstellungen → Restore-Server), der die Produktions-PBS-Datastores lokal vorhält (per Pull-Sync, je Datastore+Namespace).

### Voraussetzungen

- **Dedizierter, leerer PVE-Host.** Auf dem Host und seinem Ziel-Storage darf **nichts** anderes leben — ein harter Reaper löscht beim Start, vor und nach jedem Test alles, was nicht zu einem laufenden, bekannten Vorgang gehört.
- **Nur lokale PBS-Datastores**, die die Quelle exakt spiegeln. Das Matching erfolgt über das exakte 3-Tupel `(PBS-Name, Datastore, Namespace)`. Was der Host nicht „bei sich" sieht, gilt als *nicht auto-restaurierbar* (kein Offsite-Backup) und wird nie eingereiht.
- **SSH-Zugang** zum Restore-Host (Host, User, Private Key). Mehr braucht es nicht: Die App leitet die API-URL vom SSH-Host ab und legt den API-Token (`root@pam!b-sentinel`, ohne Privilege-Separation) selbst per SSH an — dieselbe SSH-Verbindung erledigt auch Bridge, LXC/dnsmasq und Reaper. Der Host-Key wird beim ersten Verbindungstest automatisch gepinnt. „Token neu erzeugen" legt ihn jederzeit neu an.
- **Guest-Agent-Audit** (`VM.GuestAgent.Audit` bzw. `VM.Monitor`) auf den Produktions-Cluster-Tokens, damit IPs erfasst werden; fehlt das, trägt man die primäre IP je VM manuell ein.
  Geprüft werden nur IPs auf den **echten Netzwerkkarten** der VM (MAC steht in der VM-Konfiguration); Docker-Bridges, `wg0` und andere gastinterne Interfaces werden übersprungen. Hat der DHCP des Helfers die IP vergeben, wird sie zuerst geprüft.
- **Management-Netz** (statisch, kein DHCP): Interface/Bridge, optionale VLAN-ID und ein IP-Bereich (von–bis). Je Helfer eine IP; sind alle belegt, wartet die Queue. Das Sandbox-Netz spricht nie nach außen, daher ohne Gateway und immer mit /24.
- **Sandbox-Bridge**: eine portlose, VLAN-aware Bridge (Default `vmbr9`, MTU 1500), die die App idempotent per SSH anlegt — der Traffic verlässt den Host nie. Die NICs der restaurierten VM werden darauf fest auf MTU 1500 gesetzt, damit auch eine Quell-VM mit Jumbo Frames (`mtu=9000`) startet. Vor dem Start entfernt die App außerdem PCI-Passthrough (`hostpciN`) sowie CPU- und RAM-Affinität (`affinity`, `numaN` mit `hostnodes`): Der Restore-Host hat eine andere CPU, die gepinnten Kerne bzw. NUMA-Knoten gibt es dort womöglich nicht. `numa: 1` (NUMA-Emulation ohne Host-Bindung) bleibt.

### Betrieb

Eine globale Single-Slot-Queue arbeitet fällige, aktivierte VMs nacheinander ab (nie zwei aktive Tests gleichzeitig). Der **Turnus** ist zugleich das Fälligkeits-Intervall (Monat/Quartal/Halbjahr/Jahr → 30/91/182/365 Tage); die frühere kriterialitätsbasierte Einstufung entfällt. Vor jedem Lauf prüft der Scheduler, ob die VM in den freien Platz passt — **Disk** auf dem Ziel-Storage und **RAM** des Hosts. Vom RAM bleiben dem Host immer 10 % reserviert, mindestens 10 GB; passt eine VM gerade nicht, wird sie übersprungen und die nächste probiert (kein Dauer-Rappeln — ein Durchlauf endet, sobald nichts mehr passt, und wird beim nächsten Sync erneut versucht). Restore-Phase ohne festes Timeout: Abbruch nur bei Task-Fehler oder echtem Hänger (adaptiver Backstop). Ergebnis `passed`/`limited` setzt die Fälligkeits-Uhr zurück, `failed`/`error` nicht (Retry-Kadenz, Default 1 Woche) und löst eine Benachrichtigung aus. Optional bleibt eine fehlgeschlagene Umgebung **gehalten** zum manuellen Testen; mehrere Holds koexistieren (durch RAM/Disk begrenzt). Live-Fortschritt (Prozent, ETA, Durchsatz) und die Host-Kapazität (RAM-Balken, Ring je Image-Storage) stehen unter `/restore`; die Menüleiste färbt das Restore-Icon nach Queue-Zustand (grün/gelb/rot, animiert bei laufendem Restore).

**VMs und LXC-Container.** Beide Gasttypen werden getestet. Ein Container wird per `pct restore` auf einen container-fähigen Ziel-Storage (`content=rootdir`) wiederhergestellt, mit `pct start` gebootet und genau wie eine VM geprüft — Liveness (ICMP/ARP) plus die konfigurierten TCP-Ports (z. B. ein Corosync-**Qdevice** auf 5403). Container haben keinen QEMU-Agent, daher kommt ihre Live-IP aus der `netN`-Config (statische `ip=`, sonst das Sandbox-DHCP). In **Einstellungen → Restore-Server** ist jeder Ziel-Storage mit **VM** (hält VM-Disks, `content=images`) und/oder **CT** (hält Container-Rootfs, `content=rootdir`) markiert, damit der richtige pro Gasttyp angehakt werden kann. Die Verteilung der Disks über mehrere Storages bleibt VM-only.

### Schutz des Restore-Hosts

Der Restore-Host ist das empfindlichste System der Installation: Er hält eine vollständige Kopie der Backups samt Schlüssel und startet wiederhergestellte Produktionssysteme. Er braucht deshalb denselben Schutz wie der PBS.

**Was auf ihm liegt:**

- die lokalen PBS-Datastores (alle gespiegelten Backups) und, bei verschlüsselten Backups, deren Schlüssel unter `/etc/pve/priv/storage/`;
- während eines Tests die wiederhergestellte VM mit ihren echten Daten; eine **gehaltene** Umgebung bleibt, bis sie freigegeben wird;
- ein API-Token `root@pam!b-sentinel` ohne Privilege-Separation.

**Was Backup Sentinel selbst absichert:**

- Restaurierte Gäste hängen nur an der portlosen Sandbox-Bridge; ihr Traffic verlässt den Host nicht. Der Helper prüft einen Gast nur, wenn die Route über das Sandbox-Bein führt (sonst Abbruch statt Zugriff auf das Produktionssystem).
- Nach jedem Test und bei jedem Start löscht der Reaper alles, was nicht zu einem laufenden Vorgang gehört, samt Disks.
- Der SSH-Hostkey wird beim ersten Verbinden gemerkt; ein geänderter Key wird abgelehnt. Token und SSH-Schlüssel liegen verschlüsselt in der Datenbank.
- Der Helper-Agent nimmt nur Anfragen mit dem Token der Anwendung an; es ist für jeden Lauf ein anderes.

**Was der Betrieb sicherstellen muss:**

- Management-Zugang (SSH 22, API 8006) nur aus dem Management-Netz und von Backup Sentinel; kein Zugang aus Client- oder Praxisnetzen.
- Kein weiterer Dienst und kein weiterer Benutzer auf dem Host; Updates wie bei den Produktions-Nodes.
- Die Sandbox-Bridge hat keinen physischen Port und keine IP auf dem Host.
- Gehaltene Umgebungen zeitnah freigeben – sie enthalten Echtdaten.
- Der SSH-Schlüssel wird nur für diesen Host verwendet; bei Verdacht Schlüssel und Token tauschen (Einstellungen → Restore-Server).
- Die Datenträger sind verschlüsselt oder der Host steht in einem zutrittsgeschützten Raum; bei Außerbetriebnahme werden sie gelöscht.
- Der Host gehört ins Verzeichnis der Systeme mit Patientendaten (Schutzbedarf wie der PBS).
