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
- PVE: Benutzer `backup-sentinel@pve`, Token `<cluster-slug>-collector` (ohne Privilege-Separation), Rolle `PVEAuditor` auf `/` und die eigene Rolle `BackupSentinelBackupList` (`Datastore.AllocateSpace`, `VM.Backup`, `VM.Config.Disk`) auf `/`. PVE kennt keinen rein lesenden Weg, Backup-Volumes aufzulisten: Im Inhalt eines Storages erscheint ein Backup nur mit `Datastore.Allocate` auf dem Storage oder mit `Datastore.AllocateSpace` plus `VM.Backup` auf der VM. Die eigene Rolle nimmt den engeren zweiten Weg – sie kann die Storage-Konfiguration nicht ändern, könnte aber Backups starten oder löschen. `VM.Config.Disk` kommt für die Restzeit-Schätzung dazu: Bei laufenden Voll-Lesedurchläufen liest Backup Sentinel die belegte Größe der VM-Disks (`GET …/storage/<id>/content/<volid>`), und PVE gibt diese Volume-Info nur mit `VM.Config.Disk` (oder `Datastore.Allocate` auf dem Storage) heraus. Ein rein lesendes Recht gibt es auch dafür nicht: `VM.Config.Disk` erlaubt zugleich, die Disks einer VM zu ändern. Backup Sentinel selbst sendet nur lesende Anfragen. Wer das Recht nicht vergeben will, nimmt es aus der Rolle; die Schätzung läuft dann ohne Belegungsinfo. Für CPU, RAM und Pinning (Tooltips der Cluster-Seite) liest der PVE-Sync je Online-Node einmal `GET /nodes/<node>/status` (`Sys.Audit`, in `PVEAuditor` enthalten) und wertet die Gast-Konfiguration aus, die er für die Disks ohnehin liest; ein Node, dessen Status nicht lesbar ist, zeigt nur Threads und RAM aus `/cluster/resources`.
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

# 5. Stack starten (zieht das Release-Image, es wird nichts gebaut)
docker compose up -d

# 6. Pruefen
docker compose ps
curl -s https://backup-sentinel.example.com/healthz
```

Das Image der Anwendung kommt fertig aus der Registry: `ghcr.io/wvogel/backup-sentinel`, bei jedem Release gebaut (siehe [Release-Images](#release-images)). Wer stattdessen aus dem Checkout bauen will, startet mit `docker compose up -d --build`.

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
| `BSENTINEL_IMAGE` | `ghcr.io/wvogel/backup-sentinel` | Repository des Release-Images (Registry/Pfad ohne Tag). `docker-compose.yml` startet `<Repository>:latest`, `deploy.sh` zieht `<Repository>:vX.Y.Z`. Nur für eine eigene Registry ändern; der Server muss dort angemeldet sein (`docker login`). Siehe [Release-Images](#release-images). |
| `BSENTINEL_BUILD` | `false` | `true`: `deploy.sh` baut das Image auf dem Server aus dem Checkout, statt es zu ziehen (für einen Fork mit eigenen Änderungen). |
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

Auf der Clusterseite stellen Admins den Backup-Conductor ein (Box *Ablauf*, eine Spalte und eine Auswahlleiste in der Gäste-Tabelle, ein Zahnrad an jedem Datastore eines registrierten PBS im Schaubild). Der `mode` eines Clusters ist `off`, `dry_run` oder `active`; ein Cluster wird nur durch seine Übernahme `active` (*Aktiver Betrieb je Cluster (Backups)* weiter unten), ein Datastore nur durch die Übernahme, die unter *Aktiver Betrieb je Datastore* weiter unten beschrieben ist, eine Offsite-Route durch ihren eigenen Schalter (*Offsite-Routen selbst ziehen* weiter unten). Das Speichern der Einstellungen braucht keine zusätzlichen Rechte auf PVE oder PBS (dabei wird dort nichts geschrieben; die Storage-Konfiguration, die der Sync ohnehin liest, wird jetzt vollständig aufbewahrt) und liegen in der Datenbank: `pve_storages` (jeder Storage des Clusters: Typ, Inhalt, Node-Beschränkung, shared, deaktiviert; bei jedem erfolgreichen Lesen ersetzt, bei einem gescheiterten Lesen behalten), `conductor_cluster`, `conductor_node`, die `c_*`-Spalten von `vm_policies`, `conductor_datastore`, `conductor_namespace`, `conductor_route` und `conductor_pbs`. Datastores, Namespaces und Routen sind über den PBS-Host (`pbs_host`: der kleingeschriebene Host der API-URL) benannt, ein PBS, den mehrere Cluster registrieren, hat also nur einen Satz Einstellungen.

Alle Routen ändern Zustand und sind deshalb nur für Admins (Viewer und Operator bekommen 403): `POST /clusters/<slug>/conductor/{cluster,guests,apply-proposal}`, `POST /conductor/datastore`, `POST /conductor/route/<id>`. Die Werte werden geprüft (Ziele müssen PBS-Storages des Clusters sein, Zeiten `HH:MM`, GC-Intervall 1 bis 30 Tage (der Observer liest 35 Tage Task-Verlauf; ein gespeicherter größerer Wert wird als 30 gelesen), Verify-Wiederholung 1 bis 365 Tage, Aufbewahrung nur `keep-*` von 0 bis 999, Limit eine PBS-Bytegröße wie `50MiB`; alles andere ergibt 400), und jede Änderung steht als `conductor.cluster`, `conductor.guests`, `conductor.apply_proposal`, `conductor.datastore` oder `conductor.route` im Audit-Log. Das Weiterleitungsziel der Datastore- und Routen-Formulare (`next`) muss ein Pfad auf diesem Server sein; sein Fragment bleibt nur erhalten, wenn es einen Reiter der Clusterseite nennt (`#overview`, `#run`), und die Cluster-Routen leiten in den Reiter, zu dem sie gehören (`cluster` und `apply-proposal` nach `#run`, `guests` nach `#overview`).

Das Gast-Formular sendet `target` (`default`, `none` oder `storage:<Name>`) und `offsite` (`default`, `none` oder `route:<id>`) als einzelne Auswahlen neben `cadence`, `fleecing` und `retention_change` mit den `keep-*`-Feldern; gesetzt wird nur, was gesendet wurde. Das Formular eines einzelnen Gasts sendet außerdem `retention_offsite_change` mit den Feldern `offsite.keep-*`: die eigene Aufbewahrung der Offsite-Kopie (`vm_policies.c_retention_offsite`, Migration 53; alle leer oder `offsite=none`: keine). Die Mehrfachauswahl sendet sie nicht und ändert sie nie. Fleecing (`default_fleecing` im Cluster-Formular, `node_fleecing.<Node>` je Node, `fleecing` je Gast) muss `off`, `default` (nur Node und Gast) oder ein Kandidat sein: ein Storage aus `pve_storages`, dessen Inhalt `images` enthält, der nicht vom Typ `pbs` und nicht deaktiviert ist (für einen Node: auf diesen Node beschränkt oder unbeschränkt). Ein Wert, der gerade gespeichert ist und den Cluster inzwischen verlassen hat, darf unverändert zurückgesendet werden. Die Offsite-Routen der Pull-Sync-Jobs werden am Ende jedes Syncs gespeichert (`conductor_route`; selbst bearbeitete Zeitfenster, Zyklus und Limit bleiben), die Auswahlen bieten sie also ohne *Aus Jobs übernehmen* an; dieser Knopf füllt außerdem die noch nicht gesetzten Standards (Route, Fleecing, Fleecing je Node).

**Pulls je Strecke.** Neben der Grenze je PBS (`pulls_per_direction`: so viele Pulls hinein und so viele heraus) gilt `pulls_per_link` am Ziel-PBS: so viele Pulls gleichzeitig aus EINEM Quell-PBS in diesen PBS. Vererbt PBS → App → eingebaut 8 (= keine eigene Grenze). Der Planer zählt alle laufenden Pulls der Strecke, die Ausführung prüft vor dem Start noch einmal gegen Backup Sentinels eigene laufende Pulls. Die Grenze hält nur Starts zurück, sie bricht nichts ab. Spalte `conductor_pbs.pulls_per_link` (Migration 45).

**Schätzung nach Größe (seit v4.19.0).** Wie lange ein Verify oder ein erster Sync dauert, schätzt Backup Sentinel aus der Größe statt pauschal mit einer Stunde. *Verify:* gelesene Menge × Tempo des Datastores. Gerechnet wird der neueste offene Snapshot voll (der PBS nimmt ihn zuerst und liest ihn ganz) und für jeden weiteren 70 Sekunden: Der PBS liest einen Chunk je Lauf nur einmal, und ein weiterer Snapshot kostet gemessen etwa eine Minute, gleich wie groß er ist (seit v4.63.6; davor 5 % seiner Größe); das Tempo ist der Median der letzten zehn eigenen Verifys dort, ein Datastore ohne eigenen Lauf nimmt den Median der anderen. *Erster Sync einer Gruppe:* Größe des neuesten Quell-Snapshots ÷ Anteil an der Leitung. Jeder PBS hat am Zahnrad das Feld *Leitung (Mbit/s)* (Up und Down gleich, leer = 600); die Leitung ist symmetrisch, jede Richtung zählt für sich: Pulls in einen PBS teilen sich seinen Download, Pulls aus ihm seinen Upload, es zählt das kleinere Ende. Ein Pull in Gegenrichtung nimmt nichts weg (seit v4.20.18). Bei einem laufenden Pull zählt einer daneben nur so lange, wie er selbst noch braucht. Was frühere erste Syncs in den Datastore davon wirklich brauchten (Nullen, Kompression, vorhandene Chunks), fließt als Faktor ein. *Folge-Syncs:* Dauer des letzten Pulls der Gruppe. Das Feld steuert kein Tempo. Geschätzte Enden tragen ein „≈“; sobald das Log ein Tempo hergibt, gilt das gemessene. Die Schätzung steuert auch den Plan (ein Verify wartet, wenn ein Backup der Gruppe vor seinem Ende anstünde; ein Pull, der nicht mehr ins Fenster passt, wartet auf das nächste). Ohne Größe oder Tempo bleibt es bei der Dauer des letzten Laufs. *Laufende* Verifys und Pulls werden bei jedem Blick neu geschätzt (seit v4.19.2). Ein Pull läuft nur im offenen Fenster seiner Route: Sein Rest zählt nur in den offenen Stunden, ein Ende nach Fensterschluss landet im nächsten Fenster. Angerechnet wird, was schon erledigt ist: die Laufzeit aller früheren, am Fensterende abgebrochenen Läufe (PBS behält die Chunks) und die Laufwerke, die laut Log durch sind, nach ihrer Größe. Ist ein Laufwerk durch, rechnet Backup Sentinel mit dem eigenen Tempo dieses Pulls hoch: jedes offene Laufwerk nach seiner Größe im Tempo der schon geholten (bei einem fortgesetzten Pull zählen nur die wirklich übertragenen, die anderen sind sofort durch), das laufende abzüglich der Zeit, die es schon läuft (seit v4.19.5). Der Balken eines laufenden Backups nimmt das aus dem PVE-Log gemessene Ende, wie die Kachel des Gasts (seit v4.19.7); bevor das Log ein Tempo hergibt, zählt die im Log genannte zu sichernde Menge geteilt durch das Tempo der früheren Backups des Gasts (seit v4.19.9).

**Vererbte Ablauf-Standards.** Jeder Wert, den die Conductor-Einstellungen leer lassen, wird geerbt: Gast → Namespace → PBS → App-Standard → eingebaute Konstante (Aufbewahrung); Datastore → PBS → App → eingebaut (GC-Intervall, Verify-Rhythmus, Verify-Wiederholung); Cluster → App → eingebaut (Startzeit, Nachtende, Wochentag); Route → App → eingebaut (Zeitfenster, Zyklusbeginn); PBS → App → eingebaut (Pulls je Richtung). Die Kette ist einmal implementiert, als reine Funktionen über schon geladene Zeilen (`app/services/conductor/settings.py`: `resolve_retention_sourced`, `resolve_value`, …), die den Wert und seine Quelle liefern (`guest`, `namespace`, `own`, `pbs`, `app`, `builtin`); Clusterseite, Dialoge und Observer (jede Minute live gelesen) benutzen sie alle. Die eingebauten Konstanten stehen nur dort. Gespeichertes NULL heißt *erben*: `conductor_cluster.start_time`, `night_end`, `weekly_day`, `conductor_datastore.gc_interval_days`, `verify_every_days` (Migration 44, auch auf `conductor_pbs`), `verify_recheck_days`, `conductor_pbs.pulls_per_direction` sowie `windows` und `cycle_start` der Route sind nullbar; `conductor_pbs` hat `gc_interval_days`, `verify_recheck_days`, `retention_daily`, `retention_weekly` und `retention_offsite` dazubekommen (additiv). Die Migration 24 setzt eine gespeicherte Zahl, die der eingebauten gleicht (18:30, 07:00, Freitag, 7 Tage, 30 Tage, ein Pull), auf NULL und lässt jede andere Zahl stehen; kein wirksamer Wert ändert sich. Die App-Standards sind `conductor.*`-Schlüssel im Speicher der App-Einstellungen (`conductor.retention_daily|weekly|offsite`, `gc_interval_days`, `verify_every_days`, `verify_recheck_days`, `start_time`, `night_end`, `weekly_day`, `windows`, `cycle_start`, `pulls_per_direction`, `pulls_per_link`; JSON für die strukturierten; ein fehlender oder unlesbarer Schlüssel heißt: eingebaute Konstante) und werden von `POST /settings/conductor/{retention,maintenance,day,sync}` geschrieben (nur Admins, geprüft wie die anderen Conductor-Werte, ein Audit-Eintrag je geändertem Schlüssel unter dessen Namen; `reset=1` entfernt die Schlüssel der Gruppe). Weitere Routen nur für Admins: `POST /conductor/pbs` (Pulls je PBS und je Strecke 1 bis 8, GC 1 bis 30, Verify-Rhythmus 1 bis 90, Verify-Wiederholung 1 bis 365, `pbs.<daily|weekly|offsite>.<keep-*>`; leere Felder speichern NULL; Audit `conductor.pbs`; der Host muss ein registrierter PBS sein) und `POST /conductor/retention` (die Aufbewahrungs-Raster des Reiters *Einstellungen*: parallele `ns_host`, `ns_store`, `ns` und `ret.<Index>.<daily|weekly|offsite>.<keep-*>`; Audit `conductor.retention`). Das Datastore-Formular speichert seine Namespaces über dieselbe Funktion und darf nur Namespaces des eigenen Datastores senden. Eine Offsite-Zeile steht in `retention_daily` und `retention_weekly` des Namespaces. Das Routen-Formular sendet `inherit_windows=1` für „keine eigenen Zeitfenster“; ein leerer Zyklus erbt.

#### Was der Dry-Run liest und speichert

Solange ein Cluster oder ein Datastore auf `dry_run` steht (bei einem aktiven Datastore handelt die Schleife auch, siehe *Aktiver Betrieb je Datastore*), beobachtet und plant die Conductor-Schleife (erste Runde 15 s nach dem Start, danach alle 60 s, im Prozess der Anwendung); steht nichts auf `dry_run`, kostet eine Runde eine Abfrage und keinen API-Aufruf. Im Dry-Run liest die Runde nur (GET): je physischem PBS eine Aufgabenliste (`/nodes/localhost/tasks?running=1`, alle laufenden Aufgaben samt Restores und Pulls) und einmal pro Stunde je Verbindung `/access/permissions?path=/system/tasks`; je Cluster im Dry-Run die laufenden Backups seiner Online-Nodes (der Cache, den die Cluster-Seite mitbenutzt, 20 s) und einmal `/cluster/tasks` für die letzten Start- und Stopp-Aufgaben der Gäste. Ein PBS oder Node, der sich nicht lesen lässt, wird 5 Minuten übersprungen, einmal beim Ausfall und einmal bei der Rückkehr geloggt, und was er hält, gilt als unbekannt: dafür wird nichts geplant. **Nötige Leserechte:** Um alle Aufgaben eines PBS zu sehen, braucht der Token `Sys.Audit` auf `/system/tasks` (die Rolle `Audit` auf `/`, wie für die bisherigen Lesezugriffe); ohne sie werden die Datastores dieses PBS nicht geplant, und der Kasten sagt das. Auf PVE genügen die Leserechte des bestehenden Tokens. Alles andere kommt aus der Datenbank, die der Sync füllt.

Was aufgezeichnet wird: die Tabelle `conductor_decisions` (was gestartet oder abgebrochen würde: Zeit, Cluster, PBS-Host, Datastore, Namespace, Gruppe, Node, Art, Schlüssel des Grundes, virtueller Start und geschätztes Ende, Abbruchzeit, Quelle eines Syncs; additiv, beim Start angelegt). Die Zeilen bleiben 14 Tage (ältere löscht die Schleife). `conductor_cluster` und `conductor_datastore` haben die neue Spalte `dry_run_since` (wann der Schalter auf `dry_run` ging; der Kasten sagt *Zeichnet seit … auf*; früher gesetzte Schalter greifen auf die erste aufgezeichnete Entscheidung zurück). Der Kasten und seine Entscheidungstabelle lesen nur diese Tabellen und das Diagramm; allein was die letzte Runde nicht lesen konnte und welche Datastores noch auf ihren Verify-Status warten, kommt aus dem Speicher, dieser Teil ist nach einem Neustart bis zur nächsten Minute leer. `GET /clusters/<slug>/conductor/run-fragment` liefert den Kasten allein (jede angemeldete Rolle, nur lesend, `204`, solange nichts im Dry-Run ist); der Reiter *Ablauf* fragt ihn höchstens einmal pro Minute ab, solange er offen und sichtbar ist. Die Startseite braucht eine gruppierte Abfrage für alle Cluster.

Die Verifikation wird je PBS gezählt: Ein per Pull auf einen anderen PBS kopierter Snapshot trägt zwar die Verify-Markierung der Quelle, gilt auf der Offsite-Seite aber erst als verifiziert, nachdem dort ein Verify lief (der im Manifest genannte Verify-Task muss auf dem eigenen Node dieses PBS gelaufen sein). Weil der Sync die Verifikation jeder Kopie speichert (Spalten `finished`, `verify_state`, `verify_upid`, `encrypted`, `verify_listed` von `pbs_snapshots`; additive Migrationen), gibt es nach dem Update für eine Gruppe keine Verify-Entscheidung, bis der nächste Sync ihres PBS die Verifikation gelistet hat (der Kasten sagt *Verify-Status noch nicht eingelesen*). Solange ein Dry-Run an ist, trägt der Eintrag *Backup* in der Navigation einen kleinen Ring (`conductor-dry_run`).

#### Bereitschaftsprüfung (nur lesend)

Der Reiter *Bereitschaft* des Clusters hat ganz oben (nur für Admins) die Checkliste *Bereitschaft*; ist der Cluster aktiv, steht sie unten im Reiter *Betrieb*, wird dort einmal im Hintergrund geladen und setzt bei einer nicht erfüllten Prüfung ein „!“ an den Reiter. `GET /clusters/<slug>/conductor/readiness-fragment` liefert sie allein (Rolle `admin`, sonst `403`; `?fresh=1` umgeht den Cache); der Reiter lädt sie beim Öffnen, die Taste *Erneut prüfen* fragt neu; weil das Ergebnis nur live entsteht, trägt der Reiter keine Marke für ein ✗. Sie liest nur (GET, je Abfrage 6 s Zeitlimit, ohne Wiederholung; ein Server, der gar nicht antwortet, wird in einem Durchlauf nur einmal gefragt), speichert nichts und wird je Cluster und Sprache 60 s im Prozess zwischengespeichert. Jede Prüfung steht für sich: schlägt eine Abfrage fehl, ist genau diese Zeile *Unbekannt* mit dem Grund, nie die ganze Liste. Gelesen wird, je Prüfung (nötiges Recht in Klammern):

- *Für den Dry-Run:* (1) jedes PBS des Diagramms und der Offsite-Routen: `/version` mit dem eigenen Token (*Fehlt*, wenn keine Registrierung antwortet); (2) alle Aufgaben lesbar: `/access/permissions?path=/system/tasks` je Registrierung (`Sys.Audit` auf `/system/tasks`, die Rolle `Audit` auf `/`; ohne sie plant der Dry-Run die Datastores dieses PBS nicht); (3) die laufenden Backups auf jedem Online-Node (`/nodes/<node>/tasks`, derselbe Zwischenspeicher wie die Cluster-Seite; ein nicht lesbarer Node gilt dem Planer als offline); (4) jeder Gast hat ein Ziel oder *kein Backup* (aus der Datenbank; bis zu 10 Gäste mit Problem werden genannt, dann *+N*); (5) Betriebsart von Cluster und Datastores des Diagramms (bereit, wenn alle im Dry-Run sind); (6) ob der Verify-Stand der Snapshots seit dem Update gelistet ist (Merker der letzten Beobachtung; *Unbekannt*, bis der nächste Sync ihn gelistet hat).
- *Für den aktiven Betrieb:* (7) `/version` von PVE (mindestens 8.2, Fleecing) und je PBS (mindestens 3.4, Pull nur verifiziert / nur verschlüsselt); (8) `/access/permissions?path=…` des PVE-Tokens für `VM.Backup` auf `/vms`, `Sys.Modify` auf `/`, `Datastore.AllocateSpace` und `Datastore.Allocate` auf den PBS-Storages (`/storage/<id>`), `Datastore.AllocateSpace` auf den genutzten Fleecing-Storages; (9) `/access/permissions?path=/datastore/<store>` des PBS-Tokens für `Datastore.Modify` und `Datastore.Verify` je Datastore des Diagramms, beim ziehenden PBS zusätzlich `Datastore.Backup` auf dem Ziel und `Remote.Read` auf `/remote/<remote>/<Quell-Datastore>` (der Namespace wird nicht einzeln geprüft); (10) `/storage` von PVE: PBS-Storages mit `prune-backups` außer `keep-all=1` oder mit dem alten `maxfiles` größer 0 (sie lassen einzelne Gast-Backups scheitern, sobald die Grenze erreicht ist); (11) je Offsite-Route `/config/remote` des ziehenden PBS (der Remote besteht) und der Besitzer der ersten Backup-Gruppe eines Gasts dieses Clusters im Ziel (`/admin/datastore/<store>/groups`) im Vergleich mit Backup Sentinels Token: gehört sie dem Token, ist es *Bereit*, sonst *Unbekannt* mit dem Besitzer im Text (eine Tatsache für die Etappe, die den Pull einrichtet, kein Fehler; gibt es noch keine Gruppe, ebenfalls *Unbekannt*); (12) die gespeicherte Job-Inventur: aktivierte PVE-Backup-Jobs, PBS-Sync-, Prune-, Verify-Jobs und GC-Zeitpläne (heute erwartet, rein zur Information; sie werden beim Umschalten deaktiviert); (13) *Fremde Aufgaben der Datenspeicher*: aus derselben Job-Inventur je Datastore im Dry-Run oder aktiv die aktivierten PBS-Prune- und Verify-Jobs mit Zeitplan und der GC-Zeitplan, deren Kommentar Backup Sentinels Kennzeichnung `backup-sentinel` nicht enthält (ein Job ohne Zeitplan startet nie von selbst und zählt nicht). Dry-Run: nur Information; aktiv: *Fehlt*. Ohne Datastore im Dry-Run oder aktiv steht eine Informationszeile. Informationszeilen zählen in der Zusammenfassung „N von M bereit“ nicht mit.

Die Rechte werden je Datastore-Pfad (`/datastore/<store>`, `/remote/<remote>/<store>`, `/storage/<id>`) geprüft, nicht je Namespace: Ein auf einen Namespace beschränktes Recht wird dort nicht erkannt. `/access/permissions` liefert je Recht nur das Weitergabe-Bit; ein aufgeführtes Recht gilt als vergeben, auch mit Wert 0. Die Aufbewahrungsgrenze (Prüfung 10) wird je PBS-Storage aus `GET /storage/<id>` gelesen, nicht aus der Liste. Die Prüfungen laufen parallel (6 Threads, je Server nur eine Abfrage gleichzeitig) unter einer Gesamtfrist von 20 s; was dann nicht fertig ist, steht als *Unbekannt* (*Zeitüberschreitung*), und ein PBS, der nicht antwortet, gilt für den ganzen Durchlauf als aus (je physischem Host). Gleichzeitige Aufrufe teilen eine Berechnung. Ein PBS, das im Diagramm steht, aber in Backup Sentinel nicht registriert ist, wird einmal als Hinweis genannt und in keiner anderen Prüfung berücksichtigt; die Betriebsart (5) ist nur ein Hinweis mit Zählung. Fehlertexte werden übersetzt (Name nicht auflösbar, Verbindung abgelehnt, Zeitüberschreitung, Zertifikat, Token); der Originaltext steht im Tooltip. Der Verify-Stand (6) ist *Unbekannt*, bis die Beobachtung seit dem Start eine Runde für den Cluster beendet hat. Die Rechte-Zeilen nennen jedes fehlende Recht mit Pfad. Die heutigen Bootstrap-Skripte vergeben nur Leserechte (PVE: `PVEAuditor` plus `VM.Backup`, `Datastore.AllocateSpace`; PBS: `Audit`, `RemoteAudit`, `DatastoreReader`), deshalb zeigen die Zeilen für den aktiven Betrieb *Fehlt*, bis die Rechte vergeben sind: Auf einem PBS fügt `pbs-bootstrap.sh --conductor <store>… --cluster-slug <slug>` die Rolle `DatastoreAdmin` auf den genannten Datastores hinzu (siehe *Aktiver Betrieb je Datastore*); `proxmox-bootstrap.sh --conductor` gibt Backup Sentinels PVE-Rolle `Datastore.Allocate` und `Sys.Modify` (gebraucht für *In PVE abstellen* und für einen aktiven Cluster).

#### Wartungsstatus je PBS (nur lesend)

Im Schaubild *Backup-Ziele und Replikation* trägt jeder registrierte PBS eine Marke (*Frei*, *Beschäftigt*, *Nicht unterbrechen*, *Nicht lesbar*; Tooltip und Dialog *Wartungsstatus – <PBS>*). Sie wird aus der Beobachtung und dem echten Plan der letzten Runde der Conductor-Schleife gebildet, nie aus einer neuen Abfrage beim Laden der Seite, ist für jede angemeldete Rolle sichtbar und fehlt, solange kein Cluster und kein Datastore im Dry-Run oder aktiv ist oder die letzte Runde älter als 5 Minuten ist. Die offene Seite holt Marke und Dialoginhalt alle 10 Sekunden neu (`GET /clusters/<slug>/conductor/lights-fragment`, jede angemeldete Rolle, nur lesend, `204` ohne aktuelle Runde; seit v4.81.1): Ein beendeter Vorgang verschwindet ohne Neuladen, spätestens mit der nächsten Runde (eine Minute). Eine Seite, die vor der ersten Runde nach einem Neustart geladen wurde, bekommt ihre Marken und Dialoge ebenso nachgereicht (`?dialogs=1` liefert den ganzen Dialog; seit v4.81.3). Rot: ein Sync (auch einer, bei dem ein anderer PBS von diesem zieht), eine GC oder ein Restore; gelb: nur ein Verify einer Gruppe, ein Prune oder ein Backup; grün: nichts läuft und nichts steht innerhalb einer Stunde an; grau: die letzte Runde konnte die Datastores des PBS nicht lesen. Sie kennt nicht, was die eigenen Zeitpläne des PBS oder die Jobs von PVE später starten. Dafür liest die Runde je PBS zwei weitere Dinge, nur lesend (GET): die Datastore-Konfiguration (Wartungsmodus) und den GC-Status. Die PBS-Aufrufe, die Etappe 2 verwendet, stehen in `docs/conductor-pbs-api.md`. Die Pfeile des Schaubilds sind so dick, wie ihre Leitung schnell ist, und tragen die Bandbreite in sich: zwischen zwei PBS die kleinere der beiden Angaben *Leitung (Mbit/s)*, vom Cluster zum nahen PBS (erste Spalte) 10 Gb/s, vom Cluster zu einem entfernten PBS die kleinere aus dessen Leitung und der des nahen PBS. Ringe und Balken färben sich nach dem Anteil: ab 80 % in der Warnfarbe, ab 90 % in der kritischen. Die Cluster-Box nennt jeden Node mit der Zahl seiner Gäste; ein Klick auf einen Node filtert die Tabelle darunter. Läuft ein Backup, ist die Zeile des Datastores getönt, der gerade empfängt, und nennt den Gast; der Pfeil zielt auf diese Zeile. Ein langsamer Datastore trägt neben seinem Namen einen kleinen Tacho mit einer 1 (so viele schwere Vorgänge zur Zeit), im Schaubild wie im Ablauf. Der Tooltip eines Datastores zeigt die Belegung der letzten 30 Tage als kleines Diagramm (Achse von 0 bis zur Kapazität, die Reihe führt der PBS selbst) und, wo der PBS ihn bald voll erwartet, gepunktet die Prognose bis zu diesem Tag. Der Dialog listet die laufenden und anstehenden Vorgänge in Spalten: Art, Ort, Beginn, Dauer und was ein Abbruch kostet (ein kurzes Wort in der Farbe der Ampel, der Satz dazu im Tooltip). Ein Pfeil, der eine Spalte überspringt, verlässt seine Box nach unten, läuft unter allen Boxen durch und kommt von unten am Ziel an (steht dort eine Box darunter: ebenso oben herum). Über jedem Pfeil steht, was dort fließt („PVE Backup“, „PBS Pull Sync“ bzw. „PBS Push Sync“), wo der Pfeil lang genug dafür ist. Neben der Prognose des PBS (aus dem ganzen Monat) steht eine eigene aus den letzten 14 Tagen („Voll laut Trend“); das Diagramm zeichnet beide, die des PBS gepunktet, den Trend gestrichelt: Es reicht bis zum Tag, an dem der PBS „voll“ erwartet, und die Trendlinie nennt dort ihren Füllstand in Prozent; ist der Trend früher voll, endet seine Linie oben mit eigenem Punkt und Datum. Warnungen richten sich weiter nach der Prognose des PBS. Ein laufendes Verify einer Gruppe zählt nur, was es wirklich prüft: Der PBS zählt alle Snapshots der Gruppe, nimmt die neuesten zuerst und überspringt die kürzlich geprüften ganz am Ende in einem Augenblick. Als Gruppe zeigt sich der Lauf von der ersten Sekunde an („0 von 5 Sicherungen geprüft“, darunter die Volumes des ersten Snapshots), auch wenn der PBS seinen ersten Zwischenstand erst nach dem ersten Snapshot meldet. Karte, Balkenende im Ablauf und Ring nennen deshalb „1 von 5 Sicherungen geprüft“ und „Übersprungen: 26 Sicherungen, schon geprüft“; das Ende rechnet den ersten Snapshot ganz (der PBS liest jeden Chunk je Lauf nur einmal, den neuesten Snapshot also vollständig) und jeden weiteren mit der Dauer, die die weiteren dieses Laufs gebraucht haben – gemessen etwa eine Minute, unabhängig von der Größe des ersten. Ein Verify, das nicht gut endete (fehlgeschlagen oder abgebrochen), nennt am Balken und in der Tabellenzeile den nächsten Versuch mit seinem Grund („Nächster Versuch: frühestens 01:23“, „nach den Backups der Nacht“, „sobald der Datastore frei ist“ …); ein Abbruch, den nicht Backup Sentinel ausgelöst hat (etwa ein PBS-Neustart), ist rot statt blass in der Verify-Farbe (seit v4.63.8). Eine Gruppe, deren letztes Verify nicht OK endete, behält ihren Turnus, bis eines OK endet: Der PBS markiert die schon geprüften Snapshots eines abgebrochenen Laufs als verifiziert, und ohne diese Regel bliebe der Rest der Gruppe den ganzen Turnus lang offen und zählte als erledigt (seit v4.63.9). Die Volume-Zeilen der Karte haben zwei Spalten: „Größe" ist die Platte, „Daten" das, was der PBS davon wirklich liest (leerer Platz ist ein einziger Chunk). Für ein noch nicht geprüftes Volume stammt die Datenmenge aus dem letzten Verify der Gruppe und ist mit „≈" markiert; Anteil und Ende rechnen damit. Ist keine bekannt, steht „?" da, die bisher gelesene Menge und das späteste Ende („spätestens", als wäre die Platte voll belegt) (seit v4.64.0).

Läuft ein Verify einer einzelnen Sicherung, zeigt der Tooltip (am Balken im Reiter *Ablauf*, am Datastore und am PBS-Symbol) ihre Volumes einzeln mit Balken: geprüft (Größe, Dauer, Tempo), läuft (geschätzter Anteil und wann es durch ist) oder offen (Größe und Dauer beim gemessenen Tempo). Darüber stehen der Gesamtanteil, das Tempo (Volume-Größe je Sekunde und das, was der PBS dafür vom Datastore liest), die Zahl fehlerhafter Chunks und das hochgerechnete Ende. Die Zahlen stammen aus dem Task-Log des PBS und aus der Dateiliste der Sicherung; der Anteil des laufenden Volumes ist aus dem Tempo des zuletzt geprüften geschätzt und mit „≈" markiert. Der PBS schreibt die Zahlen eines Volumes erst ins Log, wenn es durch ist: Solange noch keines durch ist, rechnet die Karte mit der Schätzung vom Start („Erfahrungswert", „geschätzt", Mengen grob gerundet) oder zeigt einen laufenden Balken ohne Zahl – nie „0 %". Der Ring am Datastore füllt sich nur aus gemessenem Tempo. Hat die Sicherung nur ein Volume, entfällt die Volume-Liste.

Läuft ein Verify einer ganzen Gruppe (mehrere Sicherungen), zählt die Karte die Sicherungen, wie der Ring: „34 von 36 Sicherungen geprüft". Der PBS liest innerhalb eines Tasks jeden Chunk nur einmal – nur die erste Sicherung kostet ihre volle Größe, jede weitere nur das, was in ihr neu ist. Deshalb schätzt die Karte hier keinen Anteil aus der Größe einer Sicherung. Sie nennt das zuletzt gelesene Tempo, die Fehler, das hochgerechnete Ende der Gruppe und listet in der Reihenfolge des PBS: wie viele Sicherungen davor geprüft wurden, die letzten fünf mit der wirklich gelesenen Menge und Dauer, die Sicherung, die gerade geprüft wird, und wie viele noch offen sind.

### Aktiver Betrieb je Cluster (Backups)

**Opt-in je Cluster; mit einem Cluster, Datastore oder einer Route beginnen, aus dem bzw. der sich wiederherstellen lässt.** Bei einem Cluster, den ein Admin auf *aktiv* schaltet, sichert Backup Sentinel die Gäste selbst: ein vzdump je Gast zu seinem EINEN Ziel-Storage, die kürzesten zuerst, höchstens eines je Knoten und höchstens zwei je Ziel-Datastore (auch auf einem als langsam markierten: Entscheidung des Betreibers vom 2026-11-29; eines, solange dort ein Verify läuft, seit v4.8.0), ein fehlgeschlagener Gast einmal erneut am Ende der Warteschlange seines Knotens, nach dem zweiten Fehlschlag bleibt er für den Tag liegen (*braucht Aufmerksamkeit*). Jeder Lauf übernimmt die Job-Optionen des Gasts (Modus, Notiz-Vorlage, Performance, Bandbreite, Fleecing), sendet `remove=0` (PVE prunt nie; das Prunen macht Backup Sentinel auf aktiven Datastores); einen `notification-mode` sendet Backup Sentinel nicht, PVE meldet diese Läufe über sein eigenes Benachrichtigungssystem wie jedes Backup. Backup Sentinel startet nie zwei Backups eines Gasts (Planer, Live-Prüfung in PVE, Datenbank), bricht nie ein Backup ab, das es nicht selbst gestartet hat, und merkt sich jeden Start, bevor es ihn sendet.

**Aktiv schalten** (Reiter *Betrieb*, Box *Aktiver Betrieb*, Admins): Der Cluster muss im Dry-Run sein – eine Mindestdauer gibt es nicht (der Betreiber hat die 24-h-Mindestdauer am 2026-11-29 aufgehoben); den Dry-Run vorher ansehen. *Aktiv schalten …* liest alles frisch und zeigt: die Zeilen, die Backup Sentinels Backups brauchen (Rechte des PVE-Tokens `VM.Backup`, `Datastore.AllocateSpace`, `Datastore.Allocate`, `Sys.Modify` – vorher `proxmox-bootstrap.sh --conductor` ausführen; die laufenden Backups jedes Knotens lesbar; je Gast ein entschiedenes Ziel; der Ziel-PBS erreichbar und darf alle Aufgaben listen; keine Aufbewahrungsgrenze an den Ziel-Storages – sonst beim Storage *In PVE abstellen*, denn mit `remove=0` scheitert sonst jedes Backup mit „max backup limit“); die übrigen Zeilen der Checkliste nur zur Info; ALLE aktiven Backup-Jobs des Clusters (sie werden abgeschaltet und gemerkt, nichts wird gelöscht); das eine Ziel je Gast; jedes Paar (Gast, Storage), das ein Job heute sichert und das Backup Sentinel danach nicht mehr sichert (*entfällt: zweites Ziel* / *entfällt: kein Backup*) – jedes muss angehakt werden; Besitzer-Warnungen (ein Ziel, dessen PBS-Benutzer die vorhandene Gruppe des Gasts nicht besitzt, scheitert an der Besitzer-Prüfung); und die Notfall-Backup-Jobs, die angelegt werden.

**Fleecing-Storage mit Vorbelegung (seit v4.20.0).** PVE legt vor jedem Backup je Platte ein Fleecing-Image an und hat dafür unter der Storage-Sperre etwa 60 s. Auf einem dateibasierten Storage (`dir`, `nfs`, `cifs`, `glusterfs`, `btrfs`) entsteht es als qcow2 mit der `preallocation` des Storages, ohne Angabe `metadata`: bei Platten mit mehreren TiB dauert das auf einem NAS länger, das Backup bricht ab (`'storage-<id>'-locked command timed out`). Nutzen die Einstellungen eines Clusters (Standard, je Node, je Gast) einen solchen Storage und steht er nicht auf `off`, warnen die Einstellungen des Clusters und bieten *Vorbelegung aus* an: ein `PUT /storage/<id>` mit genau `preallocation=off` (und dem `digest` der Lesung davor), nur auf Klick, geprüft wie das Abstellen von PVEs Aufbewahrung (`Datastore.Allocate` auf dem Storage, aus `proxmox-bootstrap.sh --conductor`), im Audit-Log vermerkt. Den Wert liest Backup Sentinel mit jedem PVE-Sync aus der Storage-Liste.

**Notfall-Backup-Jobs**: je Ziel-Storage und Takt ein PVE-Job von Backup Sentinel (`bs-emg-…`, Kommentar *backup-sentinel emergency backup - do not edit*), den Backup Sentinel jeden Takt vorschiebt, sodass er nie feuert, solange Backup Sentinel läuft. Fällt Backup Sentinel aus, feuert er nachts etwa zwei Stunden später, sonst am Abend; danach täglich bis Monatsende. Stündliche Gäste sind im täglichen Job; das eigene Fleecing eines Gasts oder Knotens wird nicht übernommen. Prüfen, dass die Benachrichtigungen von PVE Sie erreichen. Sind alle Gäste eines täglichen Notfall-Jobs am Backup-Tag schon von Backup Sentinel gesichert, steht sein Termin auf dem nächsten Abend (Beginn + 2 h) statt zwei Stunden voraus. Kann Backup Sentinel einen Termin nicht vorschieben (PVE lehnt ab oder bestätigt ihn nicht), meldet es das sofort: welche Jobs, warum, wann sie feuern – und noch einmal, wenn es weniger als zwei Stunden bis dahin sind.

**Zeitzonen:** Das Nachtfenster (Beginn des Backup-Tags bis Nachtende) gilt in der Zeitzone der App; die Termine der Notfall-Jobs in der Zeitzone des ersten erreichbaren Knotens des Clusters.

**Pause / Stopp / Weiter** für den Cluster: Pause startet nichts Neues und bricht nichts ab; Stopp bricht Backup Sentinels laufende Backups des Clusters ab und schiebt die Notfall-Jobs nicht mehr vor (sie übernehmen).

**Wartungsfenster** (Reiter *Wartung*, Admins; Benutzerhandbuch, *Wartungsfenster*): Tabelle `conductor_maintenance` (Migration 41), ein Eintrag je Fenster; einmalig mit `start_at` (UTC), wöchentlich mit `weekday` (Montag = 0) und `start_time` (Ortszeit, `BSENTINEL_DEFAULT_TIMEZONE`); *Wartung beenden* setzt `ended_occurrence_start`/`ended_at`/`ended_by` nur für das laufende Vorkommen; *Verlängern um* (30, 60 oder 120 Minuten je Klick, POST `/clusters/{slug}/conductor/maintenance-extend`) setzt `extended_occurrence_start`/`extended_minutes`/`extended_by` (Migration 42) ebenfalls nur dafür, Dauer plus Verlängerung höchstens 7 Tage; Bearbeiten eines Fensters verwirft beides. Der Planer hält den Cluster in einem Fenster wie in einer Pause (`State.now` gegen die Fenster der nächsten zwei Tage, also auch im Dry-Run und in der Simulation); Executor und Pull-Executor prüfen vor jedem Start frisch (Grund `cluster_maintenance`, *Wartung bis …: Grund*; Pulls: `held_by_switch`). Die Notfall-Backup-Jobs werden weiter vorgeschoben. *backup_missed* entfällt für eine Nacht, in die ein Fenster fiel, *hourly_missed* für einen Gast, dessen Slots alle in einem Fenster lagen. Beide werden je Cluster genau einmal beurteilt – die Nacht im ersten Zyklus nach ihrem Ende, das Tagesfenster im ersten nach seinem Ende (`conductor_cluster.night_judged_for`/`hourly_judged_for`, Migration 43): ein Gast, den erst eine spätere Änderung der Einstellungen fällig macht (wöchentlich → täglich, anderes Ziel, Backup eingeschaltet), gilt nicht als verpasst. Änderungsprotokoll: `conductor.maintenance_created`/`_changed`/`_deleted`/`_ended`/`_extended` (Zeitplan und Grund); der Bericht listet sie ohne den Grund. Vergangene einmalige Fenster löscht der Tick 90 Tage nach ihrem Ende.

**Zurückgeben …**: Der Cluster geht zuerst in den Dry-Run, laufende Backups laufen zu Ende, jeder gemerkte Job wird genau so wieder eingeschaltet; ein seitdem geänderter oder gelöschter Job wird nicht angefasst, sondern gemeldet, und die Notfall-Jobs bleiben dann. Benachrichtigungen: ein fehlgeschlagenes Backup, ein Backup ohne Ergebnis, ein Gast mit zwei Fehlschlägen, ein seit zwei Tagen nicht vorgeschobener Notfall-Job.

**Kein Zurück …** (seit v4.18.0, nur im aktiven Betrieb, mit Rückfrage): legt fest, dass Backup Sentinel den Cluster dauerhaft dirigiert. Danach gibt es *Zurückgeben …* für diesen Cluster nicht mehr (auch die Route `POST /clusters/<slug>/conductor/hand-back` lehnt mit 409 ab), und der Reiter *Betrieb* heißt dann *Notfall-Jobs* (seit v4.18.2) und zeigt nur noch die *Notfall-Jobs* und *PVE prunt selbst*, solange PVE noch selbst prunt (den Kasten *Aktiver Betrieb* gibt es dann nicht mehr; ein offener Punkt – ein von PVE abgelehnter Gast, ein angehaltenes Ziel – steht seit v4.18.3 als *Offene Punkte* im Reiter *Ablauf*, der dann das „!“ trägt) – keine Checkliste *Bereitschaft* und kein Wiederherstellen der früheren PVE-Aufbewahrung. Das „!“ am Reiter kommt dann nur noch für einen Notfall-Prune-Job, der in einem eigenen Namespace des Clusters fehlt oder seit mehr als 2 Tagen nicht vorgeschoben wurde, für *PVE prunt selbst* und für offene Punkte des aktiven Betriebs. Die gemerkten PVE-Jobs werden verworfen (seit v4.18.1; in PVE bleiben sie abgeschaltet). Die Notfall-Backup-Jobs sind danach ganz Backup Sentinels eigene: Ein neuer übernimmt nichts mehr von einem früheren Job, und der nächste Lauf entfernt an den bestehenden die einst übernommene `performance` und setzt ihr `notes-template` auf `{{guestname}}` (seit v4.20.1; vorher wurde es entfernt, die Snapshots blieben ohne Kommentar). In der Oberfläche lässt es sich nicht zurücknehmen (Spalten `conductor_cluster.no_return_at`, `no_return_by`; Audit-Ereignis `conductor.cluster_no_return`). Die Schalter der Datastores und Routen bleiben, wie sie sind.

**Gäste, die es in PVE nicht mehr gibt (seit v3.43.11):** eine Regel aus dem, was der PVE-Sync speichert (`db_clusters.gone_sql`): `vms.missing_since` gesetzt (der letzte erfolgreiche Abruf von `/cluster/resources` listete die VMID nicht), der zuletzt bekannte Knoten steht nicht als offline/unknown in `nodes`, und dieser Sync listete mindestens einen Gast. Planer, Nacht-Zeile, Notfall-Jobs und die Überwachung (Backup-Alter) folgen dieser Regel; Aufbewahrung, Verify und Offsite-Kopien der Gruppe laufen weiter. Die Nacht-Zeile nennt offene und fehlgeschlagene Gäste mit Grund (letzte Zurückhaltung des Executors, Ende des letzten eigenen Laufs, Knoten offline, Schalter, Nachtfenster, „noch nicht an der Reihe“) – nur aus der Datenbank.

**Takt „alle N Stunden“ (stündlich, D1–D3).** Ein Gast kann statt *täglich* oder *wöchentlich* den Takt *alle N Stunden (tagsüber)* bekommen (Gast-Formular oder *Takt setzen…*; N = 1 bis 12, Häkchen *zusätzlich nachts sichern (täglich)*, Standard an). Gespeichert in `vm_policies.c_cadence = 'hourly'`, `c_hourly_every`, `c_hourly_nightly`; das Tagesfenster je Cluster in `conductor_cluster.hourly_start/hourly_end` (Felder *Stündlich ab* / *Stündlich bis* der Box *Ablauf* im Reiter *Einstellungen*; leer = 07:00–19:00; Beginn vor Ende, kein Fenster über Mitternacht; Migration 33). Die Läufe liegen ab Fensterbeginn im Abstand N (07:00, 09:00, … bei N = 2), in der Wanduhrzeit der App-Zeitzone (über die Zeitumstellung hinweg). Ein Gast ist zu seinem Slot fällig, solange kein Backup von ihm seit dem letzten Slot geendet hat; verpasste Slots werden nicht nachgeholt – der nächste zählt. Der stündliche Lauf ist die einzige Ausnahme von der Regel „nur im Nachtfenster“: er startet nur innerhalb des Tagesfensters. Sonst gilt alles wie nachts: höchstens ein Backup je Knoten, zwei je Ziel-Datastore, nie zwei Backups eines Gasts (läuft noch sein nächtliches oder ein anderes, wartet er). Stündlich fällige Gäste stehen vor täglichen, tägliche vor wöchentlichen. Mit Häkchen bekommt der Gast zusätzlich sein normales nächtliches Backup; ohne gibt es nachts keins.
- **Aufbewahrung:** Ein stündlicher Gast nimmt die tägliche Aufbewahrung seines Namespace (oder seine eigene) – sie muss `keep-hourly` ≥ 1 enthalten. Das Formular lehnt *stündlich* sonst ab (400 mit Grund), und die Bereitschaftszeile *Aufbewahrung der stündlich gesicherten Gäste* steht auf ✗ (sie sperrt das Aktiv-Schalten). Das Prune nach jedem neuen Snapshot (aktiver Datastore) prunt mit dieser Aufbewahrung.
- **Was der Takt nicht tut:** Offsite-Kopien werden nicht stündlich gezogen; die Notfall-Backup-Jobs behandeln stündliche Gäste als täglich; die Überwachung erwartet ein tägliches Backup (`backup_policy_override = 'daily'`). Die Regel „kein neuer Verify auf einem langsamen Datastore, solange die Backups der Nacht fließen“ wird von stündlichen Läufen nicht ausgelöst (ein laufender eigener Verify weicht einem Backup dort aber weiter).
- **Meldungen und Anzeige:** Ein einzelner ausgefallener Slot wird nicht gemeldet; ist im ganzen Tagesfenster kein stündlicher Lauf gelungen, kommt nach dem Fensterende einmal je Gast und Tag *hourly_missed*. Fehlschläge tagsüber zählen nicht als Versuche der Nacht und setzen keine Markierung. Die Nacht-Zeile zählt nur die Nacht; darunter steht *Tagsüber: X von Y stündlichen Läufen gesichert, Z fehlgeschlagen.* Dry-Run und Zeitleiste zeigen die stündlichen Läufe (Grund *Der stündliche Lauf ist fällig*); die Übernahme-Vorschau führt den Wechsel *täglich → stündlich* als Takt-Änderung.

**Braucht Aufmerksamkeit.** Ein Gast eines aktiven Clusters, dessen eigenes Backup in einer Nacht zweimal als Versuch fehlschlug (innerhalb von 14 Tagen) oder dessen Start PVE heute Nacht ablehnte, trägt in der Gäste-Tabelle die rote Markierung *braucht Aufmerksamkeit*, bis ein Admin sie in der aufgeklappten Zeile mit *Gesehen* quittiert (`POST /clusters/{slug}/conductor/guest/{vmid}/acknowledge`, nur Admins, im Änderungsprotokoll; `vm_policies.c_attention_ack_at`). Solche Gäste stehen in der Nacht-Zeile unter *Fehlgeschlagen*.

**Benachrichtigungen des aktiven Clusters (zusätzlich):** *emergency_backup_ran* (ein Notfall-Backup-Job von Backup Sentinel ist gelaufen, einmal je Lauf), *foreign_backup_job* (ein eingeschalteter PVE-Backup-Job, der nicht Backup Sentinels ist, im gespeicherten Job-Inventar nach der Übernahme, einmal je Job und Tag), *backup_target_unreachable* (ein Ziel-Datastore wird in der Nacht seit 15 Minuten ohne Unterbrechung nicht beobachtet – der PBS antwortet nicht oder der Datastore ist im Wartungsmodus; die Meldung nennt den Grund und seit wann; einmal je Ziel in 24 Stunden. Eine einzelne ausbleibende Antwort meldet nichts: der PBS wird im selben Durchlauf einmal neu gefragt und danach alle 5 Minuten), *hourly_missed* (siehe oben).

**Gast verschwunden oder Inventar unvollständig?** Fehlt ein Gast ab einem Sync in PVEs Antwort und gilt damit als *nicht mehr vorhanden*, kommt einmal die Meldung „<Name> (<vmid>) ist in PVE nicht mehr vorhanden – wird nicht mehr gesichert; die Backups bleiben erhalten“. Fehlen in EINEM Sync mehr als 3 Gäste UND mehr als 20 % der Gäste des Clusters (z. B. eine eingeschränkte Token-ACL oder ein Pool, den der Token nicht sieht), gelten sie noch nicht als verschwunden (`vms.missing_unconfirmed`): Planer, Nacht-Zeile, Notfall-Jobs und Überwachung behalten sie, bis der nächste erfolgreiche Sync es bestätigt; stattdessen kommt einmal „Inventar unvollständig? <n> Gäste fehlen in PVEs Antwort“. Ein eigenes Backup, dessen Status nicht lesbar bleibt, wird 24 h nach seinem Start als verloren geschlossen (einer ohne UPID nach 2 h) – gemessen an der Zeile, also auch über Neustarts hinweg.

### Backup auf Wunsch (Jetzt sichern)

Seit v4.32.0 kann ein Admin für einen einzelnen Gast ein Backup anfordern (Details des Gasts, Kasten *Backup*, Knopf *Jetzt sichern*; Bedienung im Benutzerhandbuch). Was dabei gilt:

- **Nur in aktiven Clustern.** Der Wunsch ist eine Zeile in `conductor_backup_requests` (Migration 54), kein Aufruf an PVE: Der Planer startet das Backup wie jedes andere, über denselben Ausführer, mit denselben Live-Prüfungen. Je Gast gibt es höchstens einen offenen Wunsch.
- **Vorrang, keine Sonderrechte.** Gewünschte Backups stehen vor allen anderen fälligen (unter sich nach Zeitpunkt des Wunsches). *jetzt* überspringt nur das Nachtfenster; alles andere gilt weiter: ein vzdump je Node, die Plätze am Datastore, Stopp und Pause (global, Cluster), Wartungsfenster, PBS in Wartung, ein gesperrter Gast, das Ziel des Gasts. Ein Wunsch *heute Nacht* startet ab Beginn des Nachtfensters.
- **Fristen.** *jetzt* verfällt nach 24 Stunden, *heute Nacht* mit dem Ende dieses Nachtfensters. Ein verfallener oder fehlgeschlagener Wunsch wird gemeldet (*Backup auf Wunsch verfallen / fehlgeschlagen*) und nicht wiederholt; die normalen Versuche des Gasts zählt er nur, wenn der Gast ohnehin fällig war. War der Node nur belegt, bleibt der Wunsch offen; lehnt PVE den Start ab, endet er als fehlgeschlagen. Verschwindet der Gast aus PVE, wird sein offener Wunsch ohne Meldung zurückgenommen.
- **Schutz.** Mit Schutz (1–365 Tage, vorbelegt 7) setzt Backup Sentinel am Snapshot dieses Backups das `protected` des PBS und nimmt es nach Ablauf wieder weg – an der Offsite-Kopie über die bestehende Regel *Schutz folgt der Quelle*. Dafür muss der Ziel-Datastore des Gasts *aktiv* sein; sonst lässt der Dialog nur *kein Schutz* ohne Kommentar zu. Ändert jemand den Schutz von Hand am PBS, lässt Backup Sentinel ihn so und zeigt „Schutz von Hand geändert“. Solange der Schutz eines gerade beendeten Backups noch aussteht, wird dessen Gruppe nicht geprunt (höchstens 24 Stunden).
- **Kommentar.** Höchstens 200 Zeichen, eine Zeile; er steht als zweite Zeile in den Notizen des Snapshots (die erste bleibt der Gastname).
- **Protokoll.** Anfordern, Zurücknehmen und *Schutz aufheben* stehen im Einstellungs-Auditlog (`conductor.backup_requested`, `conductor.backup_request_withdrawn`, `conductor.backup_protection_released`).

### Aktiver Betrieb je Datastore

Für einen Datastore, den ein Admin auf *aktiv* schaltet, führt Backup Sentinel Prune, Garbage Collection (GC) und Verify selbst aus, statt der geplanten Jobs; Backups folgen dem Schalter des Clusters (*Aktiver Betrieb je Cluster (Backups)*), Pulls dem der Route (*Offsite-Routen selbst ziehen*). Der Klick eines Admins auf *In PVE abstellen* ändert außerdem eine PVE-Einstellung (`prune-backups=keep-all=1` an diesem Storage oder Backup-Job, siehe *PVE prunt selbst – abstellen*). Das ist **opt-in je Datastore und standardmäßig aus**; auf einer bestehenden Installation ändert sich nichts, bis ein Admin einen Datastore aktiv schaltet, und ein Datastore bleibt auf `off` oder `dry_run` (nur lesend), solange das niemand tut. Die Entscheidung steht in [ADR-0006](adr/0006-sentinel-may-conduct-production.md). Opt-in; mit einem Cluster, Datastore oder einer Route beginnen, aus dem bzw. der sich wiederherstellen lässt, beobachten und erst dann weitere umschalten.

#### Was Backup Sentinel auf einem aktiven Datastore tut

- **Prune je Gruppe.** Nach einem neuen Snapshot einer Gruppe (egal, wer ihn geschrieben hat: ein Backup, ein Pull-Sync, ein manuelles Backup) prunt Backup Sentinel genau diese Gruppe mit der Aufbewahrung, die für sie gilt (Überschreibung des Gasts, sonst die Aufbewahrung des Namespace für die Kadenz des Gasts, sonst PBS-, App- und eingebaute Standards; die Offsite-Kopie eines Gasts folgt seiner eigenen Offsite-Aufbewahrung, sonst der Offsite-Aufbewahrung des Namespace, in den der Sync schreibt; *nicht prunen* am Namespace schlägt beides). Beanspruchen mehrere Gäste dieselbe Gruppe (gleiche VM-ID aus zwei Clustern im selben Namespace), wird sie seit v4.31.0 nicht mehr ausgelassen, sondern nach `observer.strictest` geprunt: je keep-Option der kleinere Wert über die Optionen, die alle Regeln haben; ohne gemeinsame Option die Regel mit der kleinsten Summe. Eine Regel, die sich nicht auflösen lässt, gibt weiterhin keine Aufbewahrung (fail closed). Die Dopplung steht als Hinweis im Reiter *Bereitschaft* (`shared_group`) und als Warnzeichen in der Gäste-Tabelle. Es wartet, solange auf dem Datastore eine GC läuft oder die Gruppe gerade gesichert, synchronisiert, verifiziert oder wiederhergestellt wird; höchstens 20 Gruppen je Datastore und Runde.
- **GC nach Intervall.** Alle GC-Intervalle (Standard 7 Tage, 1 bis 30), und nur, wenn auf dem Datastore nichts anderes Schweres läuft und kein Prune. Eine laufende GC wird **nie abgebrochen**: weder durch Stopp noch durch Zurückgeben noch durch Wartung (ihr ganzer Fortschritt ginge verloren). **GC jetzt** (seit v4.33.0, Kasten *Garbage Collection* im Fenster des Datastores, nur Admins, nur aktive Datastores): `POST /conductor/datastore/gc-now` schreibt den Zeitpunkt nach `conductor_datastore.gc_requested_at` (Migration 55), `POST /conductor/datastore/gc-now/withdraw` löscht ihn; beides steht als `conductor.gc_now` im Audit-Log. Der Wunsch ist offen, bis eine GC danach erfolgreich endete, längstens 24 Stunden (`app/services/conductor/gc_request.py`; nichts wird aufgeräumt, ein alter Zeitpunkt zählt einfach nicht mehr). Der Observer gibt ihn dem Planer als `Datastore.gc_requested_at`; dort ersetzt er nur die Bedingung „Intervall abgelaufen“ – alle anderen Regeln (freier Datastore, kein Prune, abgebrochener Pull, Wartezeit nach einer gescheiterten GC, Stopp, Pause, PBS-Wartung) bleiben, und eine fällige GC geht wie sonst einem neuen Verify vor. `planner.gc_hold` nennt den Grund, aus dem sie in dieser Runde nicht startet; der Kasten zeigt ihn aus der letzten Runde. Die Route lehnt mit 409 ab, wenn der Datastore nicht aktiv ist oder dort gerade eine GC läuft.
- **Verify je Gruppe, eins nach dem anderen.** Eine Verify-Aufgabe je Backup-Gruppe, je Datastore nur eine zugleich (nie zusammen mit einer GC), für Snapshots, die nie verifiziert wurden oder deren Verify länger her ist als das Nachprüf-Alter (Standard 30 Tage). Auf einem als *langsam* markierten Datastore startet ein Verify nur, wenn dort nichts anderes Schweres läuft – außer einem Pull (hinein oder heraus), neben dem er seit v4.16.0 startet –, mit einem Lese-Thread. Seit v4.27.0 stellt *Verify: Lese-Threads* im Fenster des Datastores die Zahl ein (PBS-Parameter `read-threads`, 1 bis 32) und geht dem einen Thread des langsamen Datastores vor; leer und nicht langsam sendet Backup Sentinel nichts, dann gilt die Einstellung des PBS. Der Parameter geht nur an einen PBS ab 4.1 (Version je PBS gelesen und eine Stunde gemerkt; unlesbar = nichts senden): ein älterer würde ihn ablehnen und der Verify gar nicht starten.
- **Neue Snapshots alle N Tage, jeden Tag neu geplant (seit v4.8.0).** Der PBS liest einen Chunk nur einmal je Aufgabe: Ein Verify über die fünf Snapshots von fünf Tagen liest viel weniger als fünf tägliche Verifys. Eine Gruppe mit noch nie verifizierten Snapshots bekommt ihren Verify, wenn ihr zuletzt verifizierter Snapshot *Neue Snapshots prüfen alle … Tage* alt ist (Standard 5, 1 bis 90; Datastore → PBS → App → eingebaut, `verify_every_days`; ein halber Tag Spielraum, damit der Rhythmus nicht um einen Tag wandert; eine Gruppe ganz ohne verifizierten Snapshot und ein Snapshot, dessen Verify fehlschlug oder der zur Nachprüfung fällig ist, sind sofort dran). Die Gruppen verteilen sich so von selbst über die Tage. Jeden Tag entscheidet Backup Sentinel neu, was sinnvoll ist: kein neuer Verify auf einem Datastore, solange ein Cluster, der dorthin sichert, in seinem Nachtfenster ist und dort noch fällige Gäste hat (jeder Datastore, nicht nur langsame); sind die Backups der Nacht durch, startet zuerst die fällige Gruppe mit dem **längsten** erwarteten Verify (die Dauer ihres letzten erfolgreichen Verify, ohne einen eine Stunde), dann die anderen, die längsten zuerst, aber nur solche, die voraussichtlich vor dem Start der nächsten Nacht fertig sind. Der erste Verify des Tages startet auch dann, wenn er voraussichtlich nicht hineinpasst. **Backup Sentinel bricht nie einen Verify für ein Backup ab:** Ein Verify, der länger braucht als erwartet, läuft neben den Backups weiter, wenn nötig über zwei Tage, und auf diesem Datastore startet nichts Neues, bis er durch ist. Solange auf einem *langsamen* Datastore ein Verify läuft, schreibt dort **ein** Backup zugleich statt zwei (Planer und Live-Prüfung des Ausführers gleich). Folge für Offsite-Routen: Ein Pull kopiert nur verifizierte Snapshots, eine Offsite-Kopie kann also bis zu N Tage älter sein als das neueste Backup. Seit v4.26.4 wartet ein Verify, der länger als einen ganzen Backup-Tag braucht, nicht auf diesen ersten Platz: Er startet, sobald er an der Reihe ist, und läuft notfalls neben den Backups. Dasselbe gilt für eine Gruppe, deren letzter Verify fehlgeschlagen ist und die ein neueres, noch nicht verifiziertes Backup hat (sie wartet auch nicht auf den Turnus).
- **Ein Verify wartet auf einen Schreibvorgang seiner Gruppe, der gleich kommt.** Der PBS liest einen Chunk nur einmal je Aufgabe: Ein Verify, der um 17:24 startet, fast fünf Stunden läuft und den Snapshot des Backups um 18:30 nicht mehr erfasst, zieht einen zweiten Verify nach sich, der fast dieselben Daten liest. Backup Sentinel hält deshalb den Verify einer Gruppe zurück (andere Gruppen bekommen den Platz), solange ihr Schreibvorgang gerade ansteht oder beginnen würde, bevor der Verify fertig ist: auf einem Backup-Namespace das Backup des Gasts (eines Clusters auf *aktiv* bzw. im Dry-Run auf *Dry-Run*), auf einem Offsite-Namespace der Pull der Route (ein Quell-Snapshot, der noch nicht kopiert ist, oder das Backup der Quelle von heute Nacht: Backup → Pull). Als Laufzeit des Verify gilt die Dauer seines letzten erfolgreichen Verify (aus der Aufgabenhistorie, eigene Aufgaben eingeschlossen; ohne einen eine Stunde) plus 30 Minuten, höchstens 8 Stunden. Kein Warten bei einem stündlichen Gast, einem Gast, den es nicht mehr gibt, der ausgeschlossen ist oder Aufmerksamkeit braucht, einem Knoten offline oder in Wartung, einem Backup oder Pull in seiner Wartezeit nach einem Fehler, einer Route auf *aus*, einem Cluster oder einer Route, die Backup Sentinel nicht dirigiert, die pausiert, gestoppt oder im Wartungsfenster ist (jetzt oder wenn die Nacht beginnt). Ein anstehender Schreibvorgang hält den Verify höchstens bis zum Ende des Nachtfensters und höchstens 12 Stunden nach Beginn des Backup-Tags (ein Pull: 12 Stunden nach dem Ende des zu kopierenden Snapshots); danach läuft er trotzdem. Nach dem Schreiben gelten die bisherigen Regeln (nicht während geschrieben wird, nicht bevor die Liste den neuen Snapshot zeigt), und ein Verify nimmt den alten und den neuen Snapshot (auf einem Offsite-Namespace eine Aufgabe über die ganze Gruppe). Die Regel wird jede Minute aus der Datenbank abgeleitet (kein Gedächtnis: übersteht einen Neustart) und gilt im Dry-Run und im Simulator genauso. Der Reiter *Ablauf* sagt *Verify von vm/… auf … wartet auf das Backup von heute Nacht* (bzw. *… auf den Offsite-Pull*).
- **Der Name des Gasts steht im Kommentar jedes Snapshots (seit v4.20.1).** Backup Sentinels Backup-Lauf gibt immer ein `notes-template` mit: das des übernommenen PVE-Jobs, sonst `{{guestname}}` – auch ohne gemerkten Job (nach *Kein Zurück*, bei einem neuen Ziel) und in den Notfall-Jobs. Ein fertiger Snapshot ohne Kommentar im Backup-Ziel oder in der Offsite-Kopie eines Gasts bekommt dessen Namen nachgetragen: nur auf Datastores im aktiven Betrieb, nie unter Stopp, Pause oder PBS-Wartung, neueste zuerst, höchstens 20 je Datastore und Zyklus. Vor jedem Schreiben liest Backup Sentinel die Notiz frisch; ein vorhandener Kommentar wird nie ersetzt. Eine Gruppe, die zwei Gäste beanspruchen, und ein Gast ohne Namen bleiben unberührt. Es ist kein Task und steht nicht im Ablauf; je Schreibvorgang eine Logzeile (`conductor write: set notes …`). Nötiges Recht: wie beim Schützen (`Datastore.Modify`, oder `Datastore.Backup` als Besitzer); ein 403 lässt den Datastore eine Stunde ruhen.
- **Der Schutz einer Offsite-Kopie folgt ihrer Quelle (seit v3.42.0).** Ein Sync überträgt PBS' Markierung `protected` nicht. Für jeden Gast mit Offsite-Ziel gilt: Ein Snapshot, der am Backup-Ziel geschützt ist und dessen Kopie (gleiche Gruppe, gleiche Backup-Zeit) ungeschützt im Offsite-Namespace liegt, wird dort von Backup Sentinel geschützt; entscheidend ist der Schalter des Offsite-Datastores (Dry-Run notiert *würde schützen*, aktiv tut es; höchstens 20 je Datastore und Runde). Backup Sentinel nimmt einen Schutz nur zurück, wenn es ihn selbst gesetzt hat, der Quell-Snapshot noch existiert und nicht mehr geschützt ist; einen Schutz, den ein Mensch gesetzt hat, fasst es nie an, und eine Kopie, deren Quell-Snapshot weg ist, bleibt geschützt. Ein geschützter Quell-Snapshot **ohne** Offsite-Kopie (der wöchentliche Sync überträgt nur den neuesten verifizierten Snapshot) wird nicht nachgeholt – Backup Sentinel holt ihn **nicht**; wer eine Offsite-Kopie will, überträgt ihn von Hand. Die Bereitschaftsbox listet solche Snapshots je Offsite-Gruppe (Anzahl, neuester), und je Gruppe und neuestem Snapshot geht eine Benachrichtigung hinaus. Ein Schutz an einer Kopie, deren Quelle geschützt ist, gehört Backup Sentinel: wird der Schutz an der Quelle aufgehoben, hebt Backup Sentinel ihn an der Kopie auf, sofern Backup Sentinel ihn gesetzt hat. Wer eine Kopie dauerhaft behalten will, lässt die Quelle geschützt oder schützt die Kopie, BEVOR die Quelle geschützt wird. Backup Sentinel merkt sich zu jedem gesetzten Schutz die Quelle; zieht ein Gast auf einen anderen Datastore um, hebt es den Schutz nicht auf (die Kopie bleibt geschützt). Vor jedem Schreiben liest es den aktuellen Stand: eine schon geschützte Kopie bleibt unberührt, aufgehoben wird nur, solange die Quelle gerade ungeschützt ist. Eine Offsite-Gruppe, in die Gäste aus verschiedenen Quellgruppen kopiert werden, verwaltet Backup Sentinel nicht (Hinweis in der Bereitschaftsbox). Ein Schutz, dessen Setzen ohne Antwort blieb, bleibt bestehen und wird als Hinweis gezeigt; bei Bedarf von Hand aufheben.
- Alle Aufgaben, die Backup Sentinel startet, laufen unter dem Token der Verbindung (sein Name steht in der PBS-Aufgabenliste), und jede Umschaltung steht im Änderungsprotokoll. Backup Sentinel hält jede eigene Aufgabe fest (Tabelle `conductor_tasks`) und bewahrt diesen Eintrag 90 Tage auf; die Einträge zu Schützen und Aufheben bleiben für immer (sie sagen, welcher Schutz Backup Sentinels ist).

#### Was Backup Sentinel nie tut

- Der Schalter des Datastores startet **kein Backup und keinen Sync**: Backups folgen dem Schalter des Clusters (*Aktiver Betrieb je Cluster (Backups)*), Pulls dem Schalter der Route (*Offsite-Routen selbst ziehen*). Backups und Syncs kommen weiter aus den bestehenden PVE- und PBS-Jobs; der Planer sieht sie als laufende Aufgaben und plant darum herum.
- Es löscht nie einen Snapshot oder eine Gruppe beim Namen. Snapshots verschwinden nur durch PBS' eigenen Prune-Aufruf mit einer Aufbewahrung; sie ist nie strenger als die aufgelöste, und einen geschützten Snapshot prunt PBS selbst nie.
- Es bricht nie eine GC ab und nie eine Aufgabe, die es nicht selbst gestartet hat (ein Backup, einen Sync, einen fremden Verify, eine Wiederherstellung): nur den eigenen Verify, und den nur bei *Stopp*, beim Zurückgeben und auf einem langsamen Datastore für einen Pull, dessen Fenster sonst verstriche – nie für ein Backup.
- Es ändert nie einen Job, der nicht als seiner gekennzeichnet ist, mit einer Ausnahme: Bei Übernahme und Zurückgeben schaltet es die Prune-Jobs, Verify-Jobs und den GC-Zeitplan des Datastores ab und wieder an, und ein abgeschalteter fremder Prune-, Verify- oder Sync-Job wird auf einem aktiven Datastore gelöscht (siehe *Keine toten Jobs* unten). Sync-Jobs schaltet nur die Übernahme einer Route ab. Die Jobs, die Backup Sentinel selbst anlegt (die Notfall-Prune-Jobs), tragen die Kennzeichnung `backup-sentinel` im Kommentar und eine Id, die mit `bs-` beginnt.
- Der Schalter des Datastores tut nichts auf PVE (PVE schreibt Backup Sentinel nur für einen aktiven Cluster und beim Knopf *In PVE abstellen*, siehe *PVE prunt selbst – abstellen*) und nichts auf einem Datastore, der nicht `active` ist.

#### Was zuerst nötig ist

1. **Den Datastore im Dry-Run laufen lassen** und vor dem Umschalten die Box *Dry-Run* ansehen (was gestartet würde und warum). Eine Mindestdauer gibt es nicht: Der Betreiber hat die 24-h-Mindestdauer am 2026-11-29 aufgehoben.
2. **Dem Token die Rolle `DatastoreAdmin` geben**, auf dem Datastore. PBS kennt nur eingebaute Rollen, und `Datastore.Modify` (für Prune und GC) gibt es nur in `DatastoreAdmin`. Das Bootstrap-Skript auf dem PBS noch einmal im Dirigent-Modus ausführen (es nimmt den vorhandenen Benutzer `backup-sentinel@pbs` und den Token `<cluster-slug>-collector`; es wird nichts neu registriert):

```bash
# erst ansehen: zeigt die ACL-Zeilen, die es anlegen würde oder vorfindet, ändert nichts
bash <(curl -fsSL https://backup-sentinel.example.com/bootstrap/pbs-agent.sh) \
  --conductor nas-a nas-b --cluster-slug pve-berlin --dry-run

# dann vergeben
bash <(curl -fsSL https://backup-sentinel.example.com/bootstrap/pbs-agent.sh) \
  --conductor nas-a nas-b --cluster-slug pve-berlin
```

   Der Modus gibt dem Benutzer **und** dem Token (die Rechte eines Tokens sind die Schnittmenge mit denen seines Benutzers) die Rolle `DatastoreAdmin` auf `/datastore/<store>`, für genau die genannten Datastores, nie auf `/` oder `/datastore`. Er ist idempotent, gibt jede ACL-Zeile als *added* oder *present* aus und endet mit einer Warnung: **Diese Rolle könnte auch Snapshots und Gruppen löschen; Backup Sentinel hat keinen Aufruf, der das tut.** `--revoke` nimmt genau diese Zeilen wieder weg (`--conductor nas-a --cluster-slug pve-berlin --revoke`); `--dry-run` geht mit beidem. Die Argumente des normalen Onboardings sind in diesem Modus nicht nötig, und an Backup Sentinel wird nichts gesendet. Für einen aktiven Cluster und den Knopf *In PVE abstellen* gibt `proxmox-bootstrap.sh --conductor` die nötigen PVE-Rechte (siehe *Aktiver Betrieb je Cluster (Backups)*).
3. **Die Checkliste** im Übernahme-Fenster durchgehen (nächster Abschnitt). Was blockiert, ist benannt, mit dem, was zu tun ist.

#### Die Übernahme, Schritt für Schritt

Im Schaubild *Backup-Ziele und Replikation* öffnet das Zahnrad am Datastore *Ablauf – <PBS> / <Datastore>*. Das Feld *Aktiver Betrieb* zeigt *Dry-Run seit …* und den Knopf *Aktiv schalten …*, der das Bestätigungsfenster öffnet:

1. **Checkliste** (jede Zeile ✓, ✗ oder ?; jedes ✗ und ? blockiert, außer einer bestätigbaren strengeren Aufbewahrung): Der PBS antwortet; Version 3.4 oder neuer; Backup Sentinel darf alle Aufgaben listen; der Token hat `Datastore.Modify` und `Datastore.Verify` auf dem Datastore und `Sys.Audit` auf `/system/tasks` (die Zeile nennt die Rolle und wiederholt die Warnung); der Datastore ist nicht im Wartungsmodus; der Datastore ist im Dry-Run; das Job-Inventar; und je Namespace der Vergleich der Aufbewahrung; je PVE-Storage oder -Backup-Job, der selbst in den Datastore prunt, eine Zeile (bestätigbar). Die Namespace-Liste wird live gelesen; lässt sie sich nicht lesen, wird die Übernahme abgelehnt. Die PVE-Zeilen stammen vom letzten PVE-Sync (bis zu einer Stunde alt): Eine seitdem hinzugekommene PVE-Regel steht nicht in der Checkliste, der Warnkasten *PVE prunt selbst* und die Drift-Wache melden sie aber nach dem nächsten Sync. Alle Abfragen der Checkliste teilen sich eine Frist (20 s); eine nicht rechtzeitig gelesene Zeile ist *unbekannt* und blockiert.
2. **Was abgeschaltet wird**, je Job mit Namespace, Tiefe, Aufbewahrung und Zeitplan: jeder aktivierte Prune-Job und jeder Verify-Job mit Zeitplan sowie der GC-Zeitplan des Datastores. Jobs, die schon aus sind, werden nicht gemerkt. Ein Verify-Job und der GC-Zeitplan werden durch Entfernen ihres Zeitplans abgeschaltet, ein Prune-Job durch `disable`.
3. **Vor jedem Schreiben wird das Original gemerkt** (Tabelle `conductor_takeover` in der Datenbank), dann wird der Job mit dem Digest des PBS geändert, sodass eine Änderung dazwischen abgelehnt statt überschrieben wird. Lehnt der PBS ein Schreiben ab, bricht die Übernahme dort ab: Der Modus bleibt, wie er war, was bis dahin abgeschaltet wurde, bleibt gemerkt und lässt sich zurückgeben.
4. **Die Aufbewahrung wird übernommen** aus den Prune-Jobs, die ersetzt werden (nächster Absatz), dann wird der Datastore `active`, die Notfall-Prune-Jobs werden angelegt und das Änderungsprotokoll bekommt einen Eintrag (`conductor.activate`: abgeschaltet, übernommen, bestätigt).

Der Knopf ist ausgegraut, solange etwas blockiert. Nach dem Umschalten wacht die *Drift-Wache* über den Datastore: Ein aktivierter Prune- oder Verify-Job oder GC-Zeitplan ohne Backup Sentinels Kennzeichnung zählt als fremde Aufgabe, und die Bereitschaftszeile *Fremde Aufgaben der Datenspeicher* steht auf *Fehlt*, weil er und Backup Sentinel doppelt arbeiten würden.

**Aufbewahrung bei der Übernahme.** Die heutigen Jobs kennen eine Aufbewahrung für alle Gäste, Backup Sentinel eine je Namespace und Kadenz; die Übernahme vergleicht sie deshalb je Namespace:

- Ein Prune-Job deckt die Namespaces ab, die sein `ns` und `max-depth` nennen; ein Job ohne `ns` deckt jeden Namespace seines Datastores ab. Wo Backup Sentinel keine eigene Einstellung hat, werden die Keep-Werte des Jobs für **beide Kadenzen** (Zeile für tägliche und für wöchentliche Gäste) übernommen; bei mehreren Jobs auf einem Namespace gewinnt je Keep-Option der großzügigste Wert.
- Ein Prune-Job ohne jede `keep`-Option oder ein Namespace, den kein Job abdeckt, wird als **nicht prunen** übernommen (ein Kästchen je Namespace im Aufbewahrungs-Raster; es heißt „keine Aufbewahrung“, nie „Standard“, und gilt vor der eigenen Aufbewahrung eines Gasts).
- Wo Backup Sentinel schon eine Einstellung hat, die nicht nachweislich mindestens behält, was der heutige Job behält (oder prunen würde, wo kein Job prunt), ist die Zeile ✗ *strenger als der heutige Job*, und die Übernahme wird abgelehnt, es sei denn, im Bestätigungsfenster wird die ausdrückliche Bestätigung für genau diesen Namespace angehakt (wird protokolliert). Überschreibungen einzelner Gäste werden gezählt, die strengeren benannt, nicht verglichen. *Mindestens, was der heutige Job behält* heißt: dieselben Keep-Optionen mit jeweils mindestens so hohem Wert, oder eine Simulation auf einer regelmäßigen Historie (ein Backup am Tag und eines je Woche, jeder Tag aus elf Jahren; mit `keep-last` oder `keep-hourly` im Spiel auch zwei bis drei am Tag über vier Monate) findet keinen Snapshot, den der heutige Job behält und Backup Sentinel löschen würde. PBS-Prune ist nicht monoton: ein höherer Wert oder eine Option mehr garantiert **nicht**, dass mehr bleibt (einen Snapshot, den eine Option entfernt, überspringen die späteren; `keep-monthly 5` plus `keep-weekly 1` kann den einzigen Snapshot eines Monats löschen, den `keep-monthly 5` allein behält). Dieselbe Prüfung gilt für eine übernommene Aufbewahrung, die aus mehreren Jobs oder aus einer Pull-Wurzel und ihren Unter-Namespaces zusammengeführt ist: Könnte sie mehr löschen als eine ihrer Quellen, braucht die Zeile ebenfalls die ausdrückliche Bestätigung. Die Simulation ist eine Schätzung: Sie nimmt tägliche Läufe in fester Reihenfolge an, eine echte Historie kann abweichen.
- Ein Unter-Namespace einer Pull-Wurzel (Offsite-Kopien, kein Gast sichert direkt hinein) folgt der Offsite-Aufbewahrung dieser Wurzel: Er wird gegen sie verglichen, und die Wurzel übernimmt den großzügigsten Wert über sich und ihre Unter-Namespaces.

#### Keine toten Jobs (seit v4.25.0)

Ein Job, den der PBS nie mehr von selbst startet, zeigt dort nur noch seinen letzten Lauf – alt oder fehlgeschlagen. Auf einem aktiven Datastore löscht Backup Sentinel deshalb jeden fremden Prune-Job, der deaktiviert ist oder keinen Zeitplan hat, und jeden fremden Verify-Job ohne Zeitplan; wo eine aktive Route in den Datastore zieht, auch jeden fremden Pull-Sync-Job ohne Zeitplan. Das geschieht direkt nach der Übernahme und für schon aktive Datastores im laufenden Betrieb (je Datastore höchstens eine Abfrage pro Stunde, unter einem globalen Stopp nicht). Ein Job mit Zeitplan, der eingeschaltet ist, wird nie gelöscht: Der Schreiber liest ihn unmittelbar vorher noch einmal und sendet den Digest mit.

- Ein Job, den die Übernahme abgeschaltet und gemerkt hat, bleibt gemerkt (Markierung `deleted` in `conductor_takeover` bzw. `conductor_route_jobs`); *Zurückgeben …* legt ihn genau so wieder an.
- Ein Job, der schon vorher aus war, ist nicht gemerkt und wird nicht wieder angelegt; seine Konfiguration steht im Änderungsprotokoll (`conductor.jobs_tidied`).
- Je Datastore bleibt ein Verify-Job von Backup Sentinel ohne Zeitplan stehen (Id `bs-vfy-…`, Kommentar `backup-sentinel: verify on this datastore is run by Backup Sentinel …`): Er läuft nie und sagt nur, wer hier verifiziert. Für Prune sagen das die Notfall-Prune-Jobs, für Sync der Notfall-Sync-Job der Route. *Zurückgeben …* entfernt ihn.
- Backup Sentinels eigene Pull-Slot-Jobs (`bs-pull-…`) werden gelöscht, sobald sie 30 Minuten frei sind; der nächste Pull legt seinen Slot-Job neu an. Am PBS stehen damit außerhalb der Pulls nur die Notfall-Jobs und der Verify-Hinweis.
- Lehnt der PBS ein Löschen ab, bleibt der Job abgeschaltet und gemerkt wie vor v4.25.0; der nächste Durchlauf versucht es erneut.

#### Zurückgeben

*Zurückgeben …* im selben Feld: Der Datastore geht zuerst auf `dry_run` (nichts Neues startet), Backup Sentinels eigene laufende Verifys werden abgebrochen (nie eine GC), dann wird alles Gemerkte in umgekehrter Reihenfolge wiederhergestellt: Prune-Jobs wieder aktiviert, Verify-Zeitpläne und GC-Zeitplan wieder gesetzt (ein von Backup Sentinel gelöschter Job wird wie gemerkt neu angelegt), der Verify-Hinweis-Job und die Notfall-Prune-Jobs entfernt. Ein Job, der am PBS nicht mehr existiert, wird als solcher gemeldet; ein Job, dessen Konfiguration **zwischenzeitlich am PBS geändert** wurde, wird nicht angefasst, bleibt aus und wird deutlich gemeldet (ein Hinweis, der stehen bleibt, bis man ihn schließt, und der Datastore-Dialog führt den Eintrag als noch abgeschaltet; der Hinweis eines gescheiterten Zurückgebens bleibt ebenso stehen); nach dem Prüfen schließt *Als erledigt markieren* den Eintrag. Der Notfall-Prune-Job bleibt und wird weiter vorgeschoben (unter einem globalen Stopp nicht), solange ein gemerkter Job des Zurückgebens noch offen ist. Ist nur noch das Entfernen der Notfall-Prune-Jobs übrig und scheitert es, versucht Backup Sentinel es alle 15 Minuten erneut und schiebt sie in der Zwischenzeit nicht mehr vor: sie feuern dann höchstens 7 Tage nach dem letzten Vorschieben (gewollt). Ein Zurückgeben, das auf halbem Weg scheiterte, lässt sich wiederholen.

#### Der Notfall-Prune-Job (Totmannschalter)

Ist Backup Sentinel weg, prunte nichts mehr. Für jeden aktiven Datastore hält Backup Sentinel deshalb **einen Prune-Job je Namespace** (Tiefe 0, nur dieser Namespace; Id beginnt mit `bs-emg-`, Kommentar beginnt mit der Kennzeichnung) mit der **großzügigsten dort geltenden Aufbewahrung** (je Keep-Option das Maximum über den Standard des Namespace und die aufgelöste Aufbewahrung jedes Gasts). Weil PBS-Prune nicht monoton ist, wird dieses Maximum gegen die eigene Aufbewahrung jeder Gruppe so geprüft, wie der Job wirklich feuert: einmal, auf dem, was die eigene Regel der Gruppe übrig ließ, nach etwa 8 Tagen Backups, in denen nichts geprunt hat. Der Job muss alles behalten, was die Regel der Gruppe dann behielte (einmal angewandt oder durch ihr eigenes tägliches Prunen über diese Tage); gleiche Aufbewahrungen sind immer sicher, alles andere wird simuliert (mehr Optionen oder höhere Werte allein reichen nicht). Könnte es mehr löschen als die eigene Regel einer Gruppe, bekommt der Namespace **keinen** Job (*gemischte Aufbewahrung*). Sein Zeitplan ist ein einzelnes Datum um 03:00 Uhr PBS-Zeit, das erste 03:00 mindestens 7 Tage nach Backup Sentinels letztem Lebenszeichen, und Backup Sentinel schiebt ihn einmal täglich weiter, solange es lebt (er wird geändert, nie neu angelegt). **Bleibt Backup Sentinel weg, feuert der Job einmal, 7 Tage nach dem letzten Lebenszeichen, nicht täglich** (einen Kalenderausdruck „ab einem Datum, dann täglich“ gibt es nicht); die Zeitzone des PBS wird einmal täglich gelesen (`GET /nodes/localhost/time`), ohne sie gilt die der App. Unter einem globalen Stopp wird er nicht weitergeschoben (siehe unten), unter Pause und PBS-Wartung schon. Einen Job bekommt ein Namespace **nicht**, wenn er auf *nicht prunen* steht, wenn eine Gruppe darin keine sichere Aufbewahrung hat (ein Gast ohne Backup-Ziel, widersprüchliche Ansprüche, eine ungültige Aufbewahrung) oder wenn sich die Eingaben nicht lesen lassen; ein vorhandener Job wird dann gelöscht. Die Bereitschaftsbox listet diese Namespaces (*Kein Notfall-Prune für …*), denn wenn Backup Sentinel ausfällt, prunt dort nichts. Ein Namespace, dessen Job gewollt ist, aber auf dem PBS fehlt (laut gespeicherter Job-Konfiguration: er ließ sich nicht anlegen oder wurde von Hand gelöscht), steht als ✗-Zeile *Notfall-Job fehlt: …* da; der nächste Lauf legt ihn neu an. Lässt er sich bei der Übernahme nicht anlegen, sagt der Hinweis, dass das der nächste Lauf erledigt. Ein Job, der länger als 2 Tage nicht weitergeschoben wurde, steht auf ✗ und wird gemeldet; ein Lauf eines Prune-Jobs, während nur Backup Sentinels Notfall-Jobs eingeschaltet sind, wird einmal gemeldet.

#### PVE prunt selbst – abstellen

PVE löscht nach jedem Backup alte Sicherungen auf dem PBS, wenn der PBS-Storage oder der Backup-Job eine eigene Aufbewahrung trägt (`prune-backups`); der Kasten *PVE prunt selbst* im Reiter *Bereitschaft* (im aktiven Betrieb: Reiter *Betrieb*) zeigt das (für jeden Modus; der Reiter trägt dann ein „!“). In jeder Karte steht für Admins der Knopf **In PVE abstellen**. Er öffnet ein Bestätigungsfenster mit den gerechneten Zahlen je Namespace und Rhythmus: *heute (alle Regeln)* und *danach (ohne diese PVE-Regel)*, im Satz „danach gilt nur noch: <Regeln> – es bleiben N statt M Sicherungen (bis … zurück)“. Es warnt, wenn danach **mehr** bleibt (braucht mehr Platz auf dem PBS) oder wenn danach **keine Regel mehr** prunt (nichts wird gelöscht, bis eine andere Regel greift). Backup Sentinels Aufbewahrung zählt dabei nur auf einem *aktiven* Datastore; im Dry-Run prunt Backup Sentinel noch nicht. Alle diese Zahlen, im Kasten wie im Bestätigungsfenster, sind eine **Schätzung**: eine regelmäßige Historie (eine Sicherung pro Tag bzw. Woche), jede Regel prunt einmal täglich in fester Reihenfolge; unregelmäßige Sicherungen, eine andere Reihenfolge oder eine seltener prunende Regel können das Ergebnis ändern. Den Kasten zu füllen braucht kein zusätzliches Recht: Der Sync liest die Aufbewahrung jedes Storages aus der Storage-Liste (`GET /storage`, dafür reicht `Datastore.Audit`); nur der Knopf liest den einzelnen Storage (`GET /storage/<id>`, braucht `Datastore.Allocate`). Ein Storage, dessen Aufbewahrung nicht bekannt ist, bekommt keine Karte, sondern steht in einer gedämpften Zeile unter den Karten und zählt weder auf der Startseite noch am Tab mit.

Das ist der **einzige Schreibzugriff von Backup Sentinel auf PVE** in dieser Etappe: `PUT /storage/<id>` (nur ein Storage vom Typ `pbs`) bzw. `PUT /cluster/backup/<id>`, mit genau einem Parameter, `prune-backups=keep-all=1` („Alle behalten“). Backup Sentinel setzt den Wert ausdrücklich, statt ihn zu löschen: Ein Job ohne eigenen Wert nimmt den des Storages. Vorher liest Backup Sentinel das Objekt, merkt sich den alten Wert (Übernahme-Zeile `pve_retention` je Cluster und Objekt) und schickt beim Storage dessen `digest` mit (PVE lehnt ab, wenn inzwischen jemand geändert hat; ein Backup-Job hat in PVE keinen). Danach liest Backup Sentinel den Wert zurück und speichert ihn sofort, der Kasten warnt also nicht bis zum nächsten Sync weiter. Jeder Schreibzugriff steht im Audit-Log (alt → neu). Antwortet PVE nicht, ist das Ergebnis *unbekannt*; der nächste PVE-Sync zeigt, was gilt.

Danach zeigt die Karte „in PVE abgestellt am … von …“ mit **PVE-Aufbewahrung wiederherstellen**: Das setzt den gemerkten Wert zurück (oder löscht die Eigenschaft, wenn es vorher keine gab), aber nur, solange dort noch `keep-all=1` steht – eine Änderung von Hand überschreibt Backup Sentinel nicht. Schaltet jemand die Aufbewahrung in PVE wieder ein, warnt der Kasten nach dem nächsten Sync wieder, die Karte sagt „wurde in PVE wieder eingeschaltet (von Backup Sentinel abgestellt am …)“ und bietet den Knopf erneut an; schaltet Backup Sentinel es erneut ab, wird der gemerkte Wert durch den ersetzt, den PVE direkt vor diesem Schreiben zeigt (den ein Mensch zuletzt gesetzt hat), ein Wiederherstellen bringt also diesen zurück; ein Objekt, das noch Backup Sentinels `keep-all=1` zeigt, überschreibt ihn nie. Bei der *Rückgabe* eines Datastores listet der Dialog diese Zeilen der Cluster, die in ihn sichern, mit **PVE-Aufbewahrung wiederherstellen** – angeboten, nie automatisch.

Rechte: `proxmox-bootstrap.sh --conductor` (auf einem PVE-Knoten, als root) fügt Backup Sentinels Rolle `BackupSentinelBackupList` genau `Datastore.Allocate` und `Sys.Modify` hinzu und gibt jede als *added* oder *present* aus; `--revoke` nimmt genau diese zwei wieder weg, `--dry-run` ändert nichts. Da die Rolle auf `/` liegt, gelten sie für jeden Storage und jeden Job – deutlich gesagt: `Datastore.Allocate` auf `/` könnte jeden Storage anlegen, ändern und löschen, `Sys.Modify` auf `/` könnte Netzwerk, DNS, Uhrzeit, Paketquellen der Knoten und die Cluster-Optionen ändern. Backup Sentinel hat genau zwei Aufrufe, die diese Rechte nutzen (`PUT /storage/<id>` und `PUT /cluster/backup/<id>`, jeweils nur mit `prune-backups`), und keiner tut etwas davon. Ein Job-Schreiben braucht außerdem `Datastore.Allocate` auf dem Storage des Jobs (PVE prüft es für Nicht-root-Benutzer); ein älterer Job aus `vzdump.cron` wird nicht geändert (PVE würde ihn dabei nach `jobs.cfg` umschreiben) – den stellt man in PVE selbst um. Ebenso wenig ein Storage oder Backup-Job, der noch das alte `maxfiles` trägt (allein oder neben `prune-backups`): Sein Knopf ist ausgegraut, wo die gespeicherten Daten es zeigen, und der Klick wird mit demselben Grund abgelehnt, wo erst PVEs eigene Abfrage es zeigt (*alte maxfiles-Einstellung – in PVE von Hand umstellen*); in PVE in seiner Aufbewahrung *Alle behalten* setzen, das ersetzt `maxfiles`. Ein erneutes normales Onboarding setzt die Rolle auf ihre Grundrechte zurück: danach `--conductor` noch einmal. Solange ein Recht fehlt (`GET /access/permissions?path=/storage`, `/storage/<id>`, `/`, höchstens einmal je Minute gefragt) oder nicht lesbar ist, ist der Knopf ausgegraut und nennt den Grund und den Befehl. Die Fakten zur API stehen in `docs/conductor-pve-api.md`.

#### Pause, Stopp, Weiter, PBS-Wartung

Das alles ist für Admins und wird protokolliert (`conductor.switch`, alt → neu).

- **Pause** (global; 15 bis 1440 Minuten, danach endet sie von selbst): Nichts Neues startet, was läuft, läuft zu Ende, die Notfall-Prune-Jobs werden weiter vorgeschoben. *Weiter* beendet sie früher. Eine Pause wird abgelehnt, solange ein Stopp gilt.
- **Stopp** (global, ohne Zeitgrenze): Nichts Neues startet, Backup Sentinels eigene laufende Verifys werden abgebrochen, **eine laufende GC nicht**, und Backup Sentinel schiebt die Notfall-Prune-Jobs nicht mehr weiter, sie übernehmen also nach ihrer Zeit (ein Notfall-Job, den ein Zurückgeben nicht entfernen konnte, wird trotzdem entfernt: das nimmt nur zurück, was Backup Sentinel angelegt hat). Es bleibt so bis *Weiter*; erneutes Stoppen ändert nichts.
- **Weiter** beendet Pause oder Stopp.
- **Wartung vorbereiten** (je PBS, Standard 120 Minuten, 15 bis 1440): Auf diesem PBS startet nichts Neues, weder als Quelle noch als Ziel eines Syncs; was läuft, läuft zu Ende; die Notfall-Jobs werden weiter vorgeschoben; der Dialog der Ampel sagt, wann der PBS voraussichtlich frei ist. *Weiter* dort beendet sie früher.

Pause und Stopp gibt es global und je Cluster (seit v3.43.0); global halten sie die Aufgaben jedes aktiven Datastores, je Cluster die Backups und Pulls seiner Gäste. Wo: Die Statuszeile mit *Pause …*, *Stopp …* und *Weiter* steht oben im Reiter *Ablauf* jedes Clusters, der selbst im Dry-Run ist oder einen Datastore im Dry-Run oder aktiv hat, auf der Startseite über den Cluster-Karten, solange ein Schalter gesetzt oder ein Datastore aktiv ist, und oben in *Einstellungen → Ablauf*. Betrachter und Operatoren sehen nur den Status. *Wartung vorbereiten* steht im Dialog der Wartungsampel am PBS-Kasten. Der Punkt *Backup* in der Navigation trägt eine Marke, solange Backup Sentinel arbeitet, pausiert oder gestoppt ist oder ein Dry-Run läuft.

#### Was nicht gepruned wird

Backup Sentinel prunt die Backups eines Gasts ohne Backup-Ziel (kein Backup, Template, Ziel unbekannt) nicht, und zwar in den Namespaces, in die sein Cluster sichert, und in deren Offsite-Kopien; alte Gruppen in einem Namespace, in den kein Cluster mehr schreibt, gelten als fremd und behalten die tägliche Aufbewahrung dieses Namespace. Auch eine Gruppe, deren Aufbewahrung nicht sicher ist (widersprüchliche Ansprüche, eine ungültige Aufbewahrung, in dieser Runde nicht lesbare Eingaben), wird nicht gepruned: Die Regel schlägt im Zweifel zu Gunsten des Behaltens aus. Ein Namespace ohne eigene Aufbewahrung wird nach dem Standard der Kette gepruned (PBS, App, eingebaut: 30 tägliche und 6 monatliche, wöchentliche Gäste 5 wöchentliche und 6 monatliche, Offsite die letzten 4) – seit v4.18.0 auch auf einem aktiven Datastore; vorher wurde dort ohne eigene Werte gar nicht gepruned. Im Aufbewahrungsblock des Reiters *Einstellungen* sagt jeder Namespace, wie viele seiner Gruppen deshalb nicht gepruned werden (*N Gruppen werden nicht geprunt (Gäste ohne Backup-Ziel)*, aus der gespeicherten Liste, ohne PBS-Aufruf); sind es keine, steht dort nichts.

#### Verify auf Sync-Zielen

Auf einem Datastore, in den ein Sync schreibt (ein Offsite-Ziel), trägt das Manifest der gezogenen Kopie den Verify-Stand der **Quelle**, und PBS' Filter `ignore-verified` würde eine Kopie überspringen, die dort nie verifiziert wurde. Backup Sentinel sendet dort deshalb immer `ignore-verified=false`, für den einen Snapshot, der auf diesem PBS nicht verifiziert ist, oder, wenn mehrere offen sind, für die ganze Gruppe in einer Aufgabe (gemeinsame Chunks werden dann einmal gelesen). Ob eine Kopie auf einem PBS als verifiziert gilt, hängt davon ab, dass die Verify-Aufgabe auf dem eigenen Node dieses PBS lief. Ein erfolgreicher Verify, nach dem der PBS dennoch keinen von ihm verifizierten Snapshot zeigt, wird als Herkunfts-Widerspruch protokolliert, gemeldet, und diese Gruppe wird 24 Stunden zurückgehalten.

#### Benachrichtigungen

Über die vorhandenen Benachrichtigungskanäle (jeweils entdoppelt): eine fehlgeschlagene GC, die Backup Sentinel gestartet hat; ein beschädigter Snapshot, den ein eigener Verify fand, und sonst eine eigene Verify-Aufgabe, die mit einem Fehler endete (zusammen genau eine Meldung je fehlgeschlagenem Verify: beim Abschluss liest Backup Sentinel einmal die Snapshot-Liste der Gruppe und meldet *beschädigt*, wenn der PBS einen Snapshot durch genau diesen Task als fehlgeschlagen markiert hat); ein Verify ohne Wirkung (Herkunfts-Widerspruch); eine überfällige GC (mehr als das Doppelte ihres Intervalls her); ein Notfall-Prune-Job, der lief; ein Notfall-Prune-Job, der länger als 2 Tage nicht weitergeschoben wurde; geschützte Quell-Snapshots ohne Offsite-Kopie (einmal je Offsite-Gruppe und neuestem Snapshot). Ein Rechtefehler (HTTP 403) hält diese Art Aufgabe auf diesem Datastore eine Stunde lang an und setzt den Bereitschafts-Cache zurück. Endet eine eigene Aufgabe mit einem Fehler (oder Warnungen), liest Backup Sentinel einmal ihr Task-Log (`GET /nodes/localhost/tasks/{upid}/log`, die letzten 2000 Zeilen, 5 s, ohne Wiederholung; beim PVE-Backup das Log, das es ohnehin liest) und speichert einen Auszug bei der Aufgabe (`conductor_tasks.log_excerpt`, höchstens 60 Zeilen / 8 KB; er lebt so lange wie die Zeile, 90 Tage). Ist das Log nicht lesbar, bleibt der Auszug leer (Log-Zeile auf INFO), die Aufgabe wird trotzdem abgeschlossen. Nach einem fehlgeschlagenen Verify speichert Backup Sentinel außerdem die Backup-Zeiten der Gruppe, wie der PBS sie danach listet (`group_snapshots`), und startet keinen Verify der Gruppe, bis ein Snapshot dazukam oder fehlt oder ein Snapshot danach verifiziert wurde (auch über einen Neustart). *Ganzes Log* im Reiter *Ablauf* (nur Admins) liest die letzten 2000 Zeilen live über die Verbindung, die die Aufgabe gestartet hat (Rechte wie für den Status: `Sys.Audit` auf `/system/tasks`).

### Offsite-Routen selbst ziehen

Eine Offsite-Route (Quell-Datastore/Namespace → Offsite-Datastore/Namespace) hat einen eigenen Schalter **Aus → Dry-Run → Aktiv**, im Fenster des Datastores (Zahnrad im Schaubild) unter jeder Route im Kasten *Backup Sentinel zieht diese Route*. Das Formular kennt nur *Aus* und *Dry-Run*; *Aktiv* geht nur über die geprüfte Übernahme *Aktiv schalten …* (aus dem Dry-Run; es gibt keine Mindestdauer – den Dry-Run vorher anzusehen ist ratsam) und zurück nur über *Zurückgeben …*. Jede Änderung steht im Audit-Log (alt → neu).

#### Was eine aktive Route tut

- Backup Sentinel zieht jede Gast-Gruppe der Route **einmal pro Zyklus** (die wöchentliche Zyklus-Einstellung der Route, unabhängig davon, wie oft der Gast gesichert wird) innerhalb der Fenster: den neuesten verifizierten und verschlüsselten Snapshot. Ein Pull, der gut endete, aber nichts kopiert hat (im Log: „no new data to pull“, z. B. zwischen einem Backup und dessen Verify gestartet), zählt nur so lange für den Zyklus, bis an der Quelle danach ein Snapshot kopierbar wird; dann ist der Pull wieder fällig. Liegt er offsite schon, wird nichts gezogen. Ein erfolgreicher Lauf eines Sync-Jobs, den Backup Sentinel nicht gestartet hat, zählt als Pull des Zyklus nur für die Gruppen, deren Gast in den Datastore sichert, aus dem dieser Job zieht (zwei Routen können aus verschiedenen Datastores in denselben Namespace kopieren). Ein Lauf, dessen Quelle nicht bekannt ist (vor v4.0 gespeichert oder Job gelöscht), zählt in einem Namespace mit mehreren Quellen nicht. Der Tab *Ablauf* nennt je aktiver Route in einer kurzen Zeile, wie viele Pulls dieses Zyklus noch ausstehen und warum sie gerade nicht laufen; eine Gruppe, die in diesem Zyklus schon gezogen wurde, zählt nicht (ihre Kopie altert bis zum nächsten Zyklus – der Normalzustand).
- Jeder Pull ist ein Lauf eines eigenen Sync-Jobs **ohne Zeitplan** (`bs-pull-…`, Kommentar mit Backup Sentinels Kennung, einer je Slot), unmittelbar davor auf genau diese Gruppe eingestellt: `group-filter=group:<gruppe>`, Namespaces, Bandbreite, `transfer-last=1`, `max-depth=0`, `remove-vanished=0`, `verified-only`/`encrypted-only` wie beim übernommenen Job. Ein `POST /pull` wird nicht benutzt (er machte den Aufrufer zum Besitzer und ließe sich nicht zuordnen).
- **Besitzer bleiben, wie sie sind.** Der Job läuft genau als der Besitzer, den die Gruppe offsite hat (je Gruppe frisch gelesen – Besitzer sind innerhalb eines Namespace gemischt); eine neue Gruppe bekommt den Besitzer des übernommenen Jobs (ohne Angabe `root@pam`). Backup Sentinel ändert nie den Besitzer einer Gruppe.
- Nie zwei Pulls derselben Gruppe, nie ein Pull neben einem Sync, der in denselben Namespace (oder darüber) läuft – auch nicht neben einem „Jetzt ausführen“ von Hand; höchstens *Pulls je Richtung* in einen PBS hinein und aus einem heraus; auf einem langsamen Datastore nicht neben einem Backup und neben einem laufenden Verify genau ein Pull (seit v4.16.0; bis dahin keiner: Der Verify einer großen Gruppe, der Tage läuft, hielt alle Pulls auf), nie in die Gruppe, die gerade verifiziert wird.
- **Ein abgebrochener Pull wird zuerst fortgesetzt.** Was ein abgebrochener oder fehlgeschlagener Pull hinterlässt (ein unfertiger Snapshot), ist keine Kopie: Der Pull bleibt fällig, und der PBS nimmt den Snapshot wieder auf (`re-sync snapshot`). Solange so ein Pull aussteht, wartet die GC des Ziel-Datastores (höchstens 14 Tage), und auf einem langsamen Ziel startet der Verify **derselben Gruppe** nicht, wenn er beim Öffnen des nächsten Fensters noch liefe (seit v4.16.0 nur diese Gruppe; Verifys anderer Gruppen laufen). **Ein begonnener Pull wird mit demselben Snapshot zu Ende geholt (seit v4.24.0).** Einem Sync-Job des PBS lässt sich kein Snapshot vorgeben: Mit `transfer-last=1` und `verified-only` nimmt er den neuesten verifizierten, und einen Snapshot, den er noch nicht kopiert hat, holt er ganz – übersprungen werden nur Volumes genau dieses Snapshots, die am Ziel schon vollständig liegen. Solange am Ziel der unfertige Snapshot eines Pulls liegt (neuer als jede fertige Kopie, an der Quelle noch vorhanden, höchstens 14 Tage alt, Route aktiv oder im Dry-Run), gilt deshalb: Die Gruppe wird an der **Quelle nicht verifiziert**, solange dieser Snapshot dort der neueste verifizierte ist (ein Verify würde einen neueren markieren, und der nächste Pull finge mit dem von vorn an), und die Gruppe wird **weder an der Quelle noch am Ziel geprunt**, was auch immer als Aufbewahrung eingestellt ist. Der Tab *Ablauf* nennt die wartenden Verifys. Verifiziert jemand anderes an der Quelle einen neueren Snapshot, kann Backup Sentinel den Wechsel nicht verhindern. Was jeder beendete eigene Pull geholt hat, liest Backup Sentinel einmal aus dessen Task-Log (Tabelle `conductor_tasks`, Spalte `pull_fetched`); daraus kommt das Tempo eines fortgesetzten Pulls. Ebenso liest Backup Sentinel nach jeder erfolgreich beendeten eigenen GC einmal, was sie freigegeben hat (Spalten `gc_removed_bytes` und `gc_pending_bytes`, Migration 56): die genauen Zahlen aus dem GC-Status des Datastores (`GET /admin/datastore/{store}/gc`), solange der noch von diesem Lauf stammt, sonst die Zeilen *Removed garbage* und *Pending removals* aus dem Ende des Task-Logs (gerundet, wie der PBS sie schreibt). GCs der letzten 35 Tage ohne Zahl werden so nachgetragen (3 je Runde, 5 s, ohne Wiederholung); ist nichts lesbar, bleibt die Zahl leer (Log-Zeile auf INFO) und wird bis zum nächsten Neustart nicht erneut gefragt.
- Am Fensterende und bei *Stopp* (global oder des Clusters) bricht Backup Sentinel **eigene** Pulls ab; *Pause* lässt sie zu Ende laufen. Ein Pull, den Backup Sentinel nicht gestartet hat, wird nie abgebrochen. Ein abgebrochener Pull kann am Ziel einen Snapshot-Ordner ohne Manifest hinterlassen; PBS listet ihn als unfertig. In einem Namespace, in den ein Pull schreibt, gilt ein unfertig gelisteter Snapshot nie als Kopie (kein Verify, kein Schutz, nicht „aktuell“), bis eine Auflistung ihn fertig zeigt – der nächste Pull holt ihn vollständig.
- Startet Backup Sentinel einen Pull und erfährt den Ausgang nicht (Zeitüberschreitung), wird er als *Ausgang unbekannt* vermerkt und nicht blind wiederholt; der nächste Takt erkennt den laufenden Task. Ein fehlgeschlagener Pull wartet mit wachsendem Abstand (Back-off) und wird einmal gemeldet; ein Gast, dessen neuester ziehbarer Snapshot länger als einen Zyklus nicht offsite liegt, wird als überfällig gemeldet.

#### Die Übernahme und die Checkliste

Die Checkliste prüft frisch: den Offsite-PBS (erreichbar, **PBS 4.1 oder neuer** – erst dort wirken `verified-only`/`encrypted-only` vor `transfer-last` –, alle Tasks lesbar), die Rechte des Tokens (`Datastore.Backup`, `Datastore.Modify`, `Datastore.Audit` auf dem Offsite-Datastore, `Remote.Read` auf `/remote/<remote>/<quell-store>`), die Besitzer der Offsite-Gruppen (✗, wo ein Pull an PBS' Besitzer-Prüfung scheitern würde; Gruppen, deren Besitzer vom heutigen Job abweicht, werden genannt – die scheitern auch heute), das Remote, den Quell-Datastore, den Dry-Run (ohne Mindestdauer), die Sync-Jobs (✗ bei einem Job, der sich mit der Route überschneidet und keiner Route gehört; Jobs einer anderen Route in denselben Namespace bleiben, wie sie sind) und die **Abdeckung**: Kopiert Backup Sentinel weniger als die heutigen Jobs (Gruppen ohne bekannten Gast – auch in Namespaces darunter, bis zur Tiefe des Jobs –, eines ausgeschalteten Clusters, mit einer anderen oder keiner Offsite-Route, unverschlüsselt, oder ein Job mit `transfer-last` ungleich 1 oder ohne `encrypted-only`/`verified-only`; ohne aktuelle Beobachtung steht die Zeile auf *Unbekannt*), ist die Übernahme gesperrt, bis ein Admin das ausdrücklich bestätigt (im Audit-Log). Ein Gast, den der heutige Job per `exclude:` ausschließt, wird von Backup Sentinel nur gezogen, wenn seine Route-Einstellung es sagt; die Vorschau nennt diesen Unterschied.

Beim Übernehmen merkt sich Backup Sentinel jeden passenden Sync-Job vollständig (Besitzer und Zeitplan eingeschlossen) **bevor** er seinen Zeitplan verliert (Sync-Jobs haben kein `disable`); es wird nichts gelöscht.

#### Der Notfall-Sync-Job

Für jede aktive Route hält Backup Sentinel einen eigenen Sync-Job `bs-esync-…`, der **einmal** feuert: am nächsten Zyklusbeginn plus 2 Stunden, der mindestens 2 Stunden voraus liegt (Datumsform `JJJJ-MM-TT HH:MM`, Zeitzone des PBS). Solange Backup Sentinel läuft, schiebt es ihn vor (praktisch eine Änderung pro Woche). Er kopiert wie der alte Job (`transfer-last=1`, `encrypted-only`, ohne `verified-only`, Filter des alten Jobs) und schließt die bekannten Gäste aus, die eine andere oder keine Offsite-Route haben. Bei *Stopp* wird er nicht vorgeschoben. Ein Lauf wird gemeldet, ein Job, der seit 2 Tagen nicht vorgeschoben wurde, ebenso.

#### Zurückgeben

*Zurückgeben …* stellt die Route zuerst auf Dry-Run (kein neuer Pull mehr), lässt laufende eigene Pulls zu Ende laufen, gibt jedem gemerkten Job genau seinen Zeitplan zurück (ein von Backup Sentinel gelöschter Job wird wie gemerkt neu angelegt) – außer einem, der seitdem gelöscht, wieder eingeplant oder anders geändert wurde: der bleibt, wie er ist, und wird gemeldet. Der Notfall-Sync-Job und die freien Slot-Jobs werden gelöscht (belegte, sobald ihr Pull endet).

#### Rechte

Auf dem **Offsite-PBS** (dem, der zieht): `pbs-bootstrap.sh --conductor <offsite-store> --conductor-remote <remote>/<quell-store> … --cluster-slug <slug>` gibt Benutzer und Token `DatastoreAdmin` auf dem Offsite-Datastore und `RemoteSyncOperator` (`Remote.Audit` + `Remote.Read`) auf genau `/remote/<remote>/<quell-store>` – eine Zeile je Quell-Datastore, nie das ganze Remote. `DatastoreAdmin` könnte auch Snapshots und Gruppen löschen; Backup Sentinel hat keinen Aufruf, der das tut, und sendet nie `remove-vanished`. `--revoke` und `--dry-run` wie gehabt.

#### Geschützte Snapshots

Ein Sync überträgt PBS' `protected`-Markierung nicht. Ein Pull überspringt alles, was älter ist als die neueste Kopie offsite: Ein älterer geschützter Snapshot lässt sich nicht mehr holen, sobald eine neuere Kopie offsite liegt; er wird gemeldet. Den Schutz der Offsite-Kopie setzt Backup Sentinel, solange der Offsite-Datastore selbst aktiv ist.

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
- `--conductor STORE… --cluster-slug SLUG [--revoke] [--dry-run]` -- ein eigener Modus, damit Backup Sentinel Datastores dirigieren darf: gibt dem vorhandenen Benutzer und Token die Rolle `DatastoreAdmin` auf genau den genannten Datastores und registriert nichts (siehe [Aktiver Betrieb je Datastore](#aktiver-betrieb-je-datastore)).

**Platzbedarf je Gast.** Ein Klick auf den Ring eines Datastores im Backup-Diagramm listet die Gäste mit Sicherungen dort, und was ihre Sicherungen belegen. PBS kennt dafür keine Zahl (Chunks werden zwischen allen Sicherungen eines Datastores geteilt), deshalb zählt Backup Sentinel die Chunks selbst: Es lädt die Index-Dateien jedes Snapshots (`.fidx`/`.didx`, rund 800 KB je 100 GB Disk) einmal herunter, rund 1 GB je PBS und Sync, die Gäste mit den kleinsten Index-Dateien zuerst, und merkt sich je Gast, welche Chunks seine Snapshots benutzen. „Belegt“ sind alle Chunks, die die Sicherungen eines Gasts brauchen. Über der Liste stehen Größe, Belegung und freier Platz des Datastores, daneben ein Kreis der ganzen Größe in ihren Teilen (die größten Gäste, die übrigen, sonstige Belegung, frei) mit dem belegten Anteil in Prozent in der Mitte; die Liste endet mit der gezählten Summe, jeder Chunk einmal. Ein Teil unter dem Mauszeiger markiert seine Zeilen. Die Anzahl der Chunks ist exakt; die Größe ist die Anzahl mal dem mittleren Chunk auf der Platte laut letzter Garbage Collection des Datastores (vor der ersten: 4 MiB je Chunk, unkomprimiert) und nie mehr, als der Datastore belegt: Läge die Schätzung darüber, gilt je Chunk die Belegung geteilt durch die gezählten Chunks. Chunks werden nicht gelesen. Für den Download der Index-Dateien reicht `Audit` nicht: Benutzer und Token brauchen die Rolle `DatastoreReader` auf dem Datastore, z. B. `proxmox-backup-manager acl update /datastore DatastoreReader --auth-id 'backup-sentinel@pbs'` und dasselbe mit `--auth-id 'backup-sentinel@pbs!<cluster-slug>-collector'`. Diese Rolle erlaubt auch, Backup-Inhalte herunterzuladen; bei clientseitig verschlüsselten Backups sind sie ohne den Schlüssel nicht lesbar, bei unverschlüsselten ist das vor der Vergabe abzuwägen. Das Bootstrap-Skript vergibt sie seit v3.29.1; auf einem früher eingerichteten PBS das Skript erneut ausführen oder die Rolle von Hand vergeben. Ohne die Rolle sagt die Liste das, alles andere läuft wie bisher.

Jeder Sync liest die Logs der noch nicht gesehenen Backup-Tasks (je ein kurzer API-Aufruf, höchstens 150 je PBS und Sync – ein neu registrierter PBS wird also über mehrere Syncs nachgeholt). Dabei wird keine Index-Datei und kein Chunk gelesen: Der Speicher hinter dem Datastore merkt davon nichts.

---

## Erscheinungsbild

Es gibt zwei Themes, jedes mit einem hellen und einem dunklen Farbsatz. Das Theme gilt für die ganze Installation; ob hell, dunkel oder automatisch, wählt jeder Nutzer selbst mit dem Umschalter in der Kopfzeile.

- **Neutral** (Standard): Schiefer `#1E293B` (Kopfzeile, Text), Blau `#2563EB` (wichtigste Aktion pro Seite), Petrol `#0D9488` (laufende Backups) auf hellem Grau `#F5F7FA`. Nicht veränderbar.
- **Eigenes:** die Farben der Installation. Unter **Einstellungen → Erscheinungsbild** steht für *Hell* und *Dunkel* je ein Farbsatz mit denselben Feldern, in Gruppen: **Flächen** (Seite, Karte, Kachel, Chip, Info-Fläche), **Linien** (Linie, Chip-Rand), **Text** (Text, Nebentext, Info-Text), **Kopfzeile** (Fläche, Rand, Text, Gedämpft, Aktiv), **Button** (Fläche, Text, Rand) und **Farben** (Akzent, Akzent-Text, Läuft, Inaktiv). Über jedem Farbsatz zeigt eine Vorschau die Wirkung sofort, noch vor dem Speichern.

Die Statusfarben (in Ordnung, Warnung, kritisch) gehören zu keinem Theme: „kritisch“ sieht in jeder Installation gleich aus.

- **Kontrastprüfung:** Neben einem Feld erscheint ⚠ mit dem gemessenen Wert, wenn Text auf seiner Fläche schwer lesbar ist (nach WCAG: Text ≥ 4,5:1, Nebentext, „Läuft“ und der aktive Punkt der Kopfzeile ≥ 3:1). Gespeichert wird trotzdem; die Warnung steht danach über dem Formular.
- **Neutral übernehmen** setzt alle Felder des eigenen Themes auf die neutralen Werte, als Ausgangspunkt.
- Solange *Neutral* gewählt ist, bleiben die Farben des eigenen Themes gespeichert.

Änderungen landen im Einstellungs-Audit, je Farbe ein Eintrag. PDF-Report und Wochenbericht übernehmen aus dem hellen Farbsatz Kopfzeile, Akzent und „Läuft“.

**Von älteren Versionen:** Die frühere Einstellung mit vier Grundfarben wird als eigenes Theme weitergeführt, mit denselben Tönen wie zuvor. Das Feld „Eigenes CSS“ gibt es nicht mehr; was dort stand, wird nicht mehr eingebunden und beim nächsten Speichern des Themes entfernt. Die Töne daraus lassen sich in die Felder des eigenen Themes eintragen.

---

## Datenbank-Verwaltung

### Sicherung

Die PostgreSQL-Daten liegen im Volume `./postgres`. Für ein logisches Backup:

```bash
docker compose exec postgres pg_dump -U backup_reports backup_reports > backup_$(date +%Y%m%d).sql
```

Alternativ `./backup.sh` im Repository-Hauptverzeichnis ausführen (z. B. täglich per Cron). Es liest `DB_USER` aus der `.env`, schreibt die Rollen und die Anwendungsdatenbank nach `./backup/<JJJJ-MM-TT>.gz` und behält die drei jüngsten Dumps. Die Zeilen der beiden Index-Tabellen für den Platz je Gast (`pbs_group_chunks`, `pbs_snapshot_chunks`) lässt es aus: Sie sind ein Zwischenspeicher von mehreren hundert MB, den Backup Sentinel selbst wieder vom PBS einliest; die Tabellen selbst sind leer im Dump. Nach dem Zurückspielen füllt sich die Platz-Anzeige je Gast über die nächsten Synchronisierungen wieder. `BACKUP_FULL=1` (in der `.env` oder beim Aufruf) nimmt auch diese Zeilen mit. Mit `BACKUP_AGE_RECIPIENT` in der `.env` (öffentlicher [age](https://age-encryption.org)-Schlüssel, `age` muss installiert sein) wird der Dump an diesen Schlüssel verschlüsselt (`<JJJJ-MM-TT>.gz.age`); der private Schlüssel gehört nicht auf diesen Server. Ohne die Variable bleibt der Dump unverschlüsselt – das genügt, wenn das Verzeichnis von einem Werkzeug vom Host kopiert wird, das selbst verschlüsselt (z. B. restic). Den Dump in jedem Fall auf einen anderen Host kopieren. Er enthält die Rollen und die Datenbank samt `CREATE DATABASE`; zurückspielen in eine frische Instanz (siehe [Zurücksetzen](#zurücksetzen), Anwendung gestoppt) mit `gunzip -c backup/<datum>.gz | docker compose exec -T postgres psql -U backup_reports postgres`.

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
docker compose down --remove-orphans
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

Das Repository enthält eine `.gitlab-ci.yml` mit den folgenden Stages.

### Pipeline-Stages

| Stage | Job |
|-------|-----|
| `lint` | `ruff check` und `ruff format --check` auf `app`, `tests` und `scripts`. |
| `test` | Die Tests in acht festen Gruppen nebeneinander (`python scripts/run_tests_parallel.py`, jede Gruppe mit eigener Datenbank; die Aufteilung steht in `tests/shard_weights.json`) gegen einen `postgres:18`-Service. `BSENTINEL_DB_TESTS=1` ist gesetzt, daher laufen auch die Datenbank-Tests (die Tabellen leeren). |
| `test` (Job `audit`) | `pip-audit` prüft die Abhängigkeiten aus `requirements.txt` auf bekannte Schwachstellen. Der Job meldet, blockiert aber nicht. |
| `test` (Job `sbom`) | Seit v4.20.2: schreibt die SBOM der Python-Seite (CycloneDX JSON, `cyclonedx-py environment` auf einer Umgebung mit genau `requirements.txt`, die indirekten Pakete eingeschlossen) als Artefakt und Abhängigkeitsbericht der Pipeline. Meldet, blockiert nicht. Die SBOM des ganzen Images (auch die OS-Pakete), als CycloneDX und SPDX, hängt an jedem GitHub-Release. Seit v4.20.6 auch die SBOMs der übrigen Images aus `docker-compose.yml` (PostgreSQL, oauth2-proxy), mit einer Liste der Digests, aus denen sie entstanden sind: beide sind per Tag benannt, eine Installation, die zu anderer Zeit gezogen hat, kann also einen anderen Stand fahren. |
| `build` (Job `build-image`) | Nur für Release-Tags `vX.Y.Z`: baut das Image einmal und schiebt es als `<Repository>:vX.Y.Z` in die Registry (siehe [Release-Images](#release-images)). Läuft auf dem Runner mit dem Tag `image-build`. Schlägt der Job fehl, wird kein Webhook gerufen. |
| `deploy` | Nur für Release-Tags `vX.Y.Z`, nach `build`: sendet einen `POST` an die URL jeder CI/CD-Variable, deren Name mit `DEPLOY_WEBHOOK` beginnt. Ein Push auf `main` ohne Tag deployt nichts. |

### Release-Images

Ein Release (Tag `vX.Y.Z`) wird **einmal gebaut** und von den Servern gezogen; kein Server baut mehr selbst. Zwei Pipelines bauen es, jede für ihre Registry:

| Wo | Image | Tags | Für wen |
|----|-------|------|---------|
| GitHub Actions (`release.yml`) | `ghcr.io/wvogel/backup-sentinel` | `vX.Y.Z` und `latest` | öffentlich, der Standard in `docker-compose.yml` und `deploy.sh` |
| GitLab CI (Job `build-image`) | die Registry des GitLab-Projekts (`$CI_REGISTRY_IMAGE`) oder `IMAGE_REPOSITORY` | `vX.Y.Z` | eine eigene, interne Installation, die nicht von GitHub abhängen soll |

`latest` zeigt auf ghcr.io immer auf die höchste Version; ein späterer Patch einer älteren Linie nimmt es nicht zurück. Das öffentliche Image ist dasselbe, das die SBOMs am GitHub-Release beschreiben.

**Eigene Registry nutzen** (z. B. die des eigenen GitLab):

1. Der Runner mit dem Tag `image-build` braucht Docker (Docker-Executor mit dem Docker-Socket des Hosts) und nimmt nur geschützte Branches und Tags; `v*` ist deshalb ein geschützter Tag.
2. Ohne weitere Variablen schiebt der Job in die Registry des Projekts und meldet sich mit dem Job-Token an. Für ein anderes Ziel: `IMAGE_REPOSITORY` (Registry/Pfad ohne Tag), `IMAGE_REGISTRY_USER` und `IMAGE_REGISTRY_PASSWORD` als geschützte CI/CD-Variablen.
3. Auf dem Server einmal als der Benutzer anmelden, unter dem `deploy.sh` läuft (root): `docker login <Registry>` mit einem Token, das nur lesen darf (in GitLab ein Deploy-Token mit `read_registry`).
4. In der `.env` des Servers `BSENTINEL_IMAGE=<Registry>/<Pfad>` eintragen.

Die Reihenfolge der Stages sorgt dafür, dass der Webhook erst gerufen wird, wenn das Image in der Registry liegt. Wer mit dem öffentlichen Image und einem eigenen Webhook auf denselben Tag ausrollt, muss das beachten: Das Image liegt erst einige Minuten nach dem Tag auf ghcr.io. `deploy.sh` bricht bis dahin ohne Änderung ab und kann einfach noch einmal laufen.

### Abgesicherte Deploy-Kette

Was auf den Server kommt, entscheidet `deploy.sh` auf dem Server – die Fassung des zuvor ausgerollten Release:

1. Es holt `main` und die Tags und nimmt den **neuesten Release-Tag** (`vX.Y.Z`) auf `main`.
2. Liegt auf dem Server die Datei `/etc/backup-sentinel/allowed_signers` (oder der Pfad in `DEPLOY_ALLOWED_SIGNERS`), wird das Release nur ausgerollt, wenn der Tag eine **gültige Signatur** eines dort eingetragenen Schlüssels trägt. Die Prüfung läuft, bevor irgendetwas vom neuen Stand ausgecheckt oder ausgeführt wird. Ohne die Datei wird nicht geprüft (Hinweis im Log).
3. Es zieht das Image dieses Tags aus der Registry (`BSENTINEL_IMAGE`, sonst das öffentliche) – **bevor** der Checkout auf den neuen Stand wechselt. Schlägt der Pull fehl (Image noch nicht da, nicht an der Registry angemeldet), endet der Rollout hier, und nichts hat sich geändert.
4. Es wechselt auf den Tag, markiert das Image als `:latest`, übergibt `data/` und `reports/` an den Benutzer der Anwendung und tauscht dann die Container (`docker compose up -d --no-build`). Die Images früherer Releases räumt es danach weg.
5. Zum Schluss (seit v4.30.1) schreibt es die vorhandenen Images dieses Repositorys ins Log und prüft, dass sowohl `:latest` als auch der laufende Container das Image dieses Tags sind. Stimmt das nicht, endet das Skript mit einer Fehlermeldung, und der Rollout gilt als fehlgeschlagen.

Mit `BSENTINEL_BUILD=true` baut der Server stattdessen selbst (`docker compose build --no-cache`), ebenfalls vor dem Tausch der Container; schlägt der Build fehl, läuft die alte Version weiter.

In GitLab gehören dazu: `main` geschützt ohne Force-Push, Tags `v*` geschützt (nur Maintainer dürfen sie anlegen), `DEPLOY_WEBHOOK` als geschützte Variable.

**Signierte Releases einrichten** (einmalig): auf dem Entwicklerrechner `git config gpg.format ssh`, `git config user.signingkey ~/.ssh/id_ed25519.pub`, `git config tag.gpgSign true`; auf dem Server eine Zeile je berechtigter Person in `/etc/backup-sentinel/allowed_signers`: `<e-mail> ssh-ed25519 AAAA…` (der öffentliche Schlüssel). Die Datei liegt bewusst außerhalb des Repositorys: Wer nur Schreibrechte im Repository hat, kann sich nicht selbst eintragen.

### CI/CD-Variablen

Unter **GitLab > Settings > CI/CD > Variables**, alle als geschützte Variablen:

| Variable | Beschreibung |
|----------|--------------|
| `DEPLOY_WEBHOOK` (oder `DEPLOY_WEBHOOK_<NAME>`) | URL, die das Deployment auf einem Server auslöst. Jede Variable wird einmal aufgerufen; schlägt ein Aufruf fehl, schlägt der Job fehl. |
| `IMAGE_REPOSITORY` | Optional: wohin `build-image` das Release-Image schiebt (Registry/Pfad ohne Tag). Ohne: die Registry des Projekts. |
| `IMAGE_REGISTRY_USER`, `IMAGE_REGISTRY_PASSWORD` | Optional, zu `IMAGE_REPOSITORY`: die Anmeldung an dieser Registry. Ohne: das Job-Token. |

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
docker compose pull backup-sentinel   # das Image des neuesten Release
docker compose up -d
```

Das gilt für das öffentliche Image, das auch den Tag `latest` trägt. Wer aus dem Checkout baut, nimmt statt der letzten beiden Zeilen `docker compose up -d --build`.

Oder verwenden Sie das mitgelieferte Deploy-Skript (als root):

```bash
DEPLOY_PATH=/pfad/zu/backup-sentinel ./deploy.sh
```

`DEPLOY_PATH` muss gesetzt sein. Das Skript holt `main` und die Tags, nimmt den neuesten Release-Tag `vX.Y.Z`, zieht dessen Image (`docker pull <BSENTINEL_IMAGE>:vX.Y.Z`) und markiert es als `:latest`, setzt den Checkout mit `git reset --hard` auf den Tag -- **lokale Änderungen an versionierten Dateien gehen verloren** -- und startet mit `docker compose up -d --no-build`. Von Git ignorierte Dateien wie `.env` bleiben erhalten. Die Images früherer Releases entfernt es danach. Ein `docker compose up -d` von Hand bleibt auf dem zuletzt ausgerollten Release, weil `:latest` lokal darauf zeigt. Die Schritte im Einzelnen und die Signaturprüfung: [Abgesicherte Deploy-Kette](#abgesicherte-deploy-kette); eine eigene Registry: [Release-Images](#release-images).

**Umstieg von einer Version vor v4.30.0:** Bis dahin hat jeder Server sein Image selbst gebaut. Das erste Update auf v4.30.0 baut noch einmal (es läuft mit dem `deploy.sh` der Vorversion), ab dem nächsten wird gezogen. Wer eine eigene Registry nutzt, trägt `BSENTINEL_IMAGE` ein und meldet den Server dort an, bevor das nächste Release kommt; ohne den Eintrag zieht der Server das öffentliche Image von ghcr.io. Wer weiter selbst bauen will, setzt `BSENTINEL_BUILD=true`.

Das Skript übergibt außerdem `data/` und `reports/` an den Benutzer, unter dem die Anwendung im Container läuft (UID/GID aus dem Image des Release). Ohne diese Rechte kann z. B. der Monatsbericht nicht geschrieben werden („Permission denied“). Dafür muss es als root laufen; sonst gibt es eine Warnung aus. Wer manuell aktualisiert, gleicht die Rechte einmal selbst an: `chown -R 1000:1000 data reports`.

Die Anwendung führt Datenbank-Migrationen beim Start automatisch durch -- manuelle Migrationsschritte sind nicht erforderlich.

Ein laufender Restore-Test übersteht ein Update: Ein bereits gestarteter Restore läuft auf dem Restore-Host weiter und wird nach dem Neustart fortgesetzt. Ein Lauf, der beim Neustart noch vor dem Restore stand (Vorprüfung, Helper), wird verworfen und an seinem Platz neu in die Queue gestellt.

### Rollback

Falls ein Update Probleme verursacht:

```bash
git checkout vX.Y.Z                                     # der Stand des früheren Release
docker pull ghcr.io/wvogel/backup-sentinel:vX.Y.Z      # bzw. <BSENTINEL_IMAGE>:vX.Y.Z
docker tag  ghcr.io/wvogel/backup-sentinel:vX.Y.Z ghcr.io/wvogel/backup-sentinel:latest
docker compose up -d
```

Images gibt es für Releases ab v4.30.0. Für einen älteren Stand oder einen einzelnen Commit: `git checkout <commit-sha>` und `docker compose up -d --build`.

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
- **VM-Restore vom PBS** (optional): „Chunks gleichzeitig" und „Threads" legen fest, wie viele Chunks ein VM-Restore parallel vom PBS lädt und auf wie vielen Threads er sie prüft, entpackt und entschlüsselt (`PBS_RESTORE_FETCH_CONCURRENCY`, `PBS_RESTORE_MAX_THREADS`; leer = Standard des Hosts, 16 / 4). Braucht `libproxmox-backup-qemu0` ab 1.5.2 (PVE 8) bzw. 2.0.1 (PVE 9); das Task-Log des Restores nennt die wirksamen Werte („fetching up to N chunks in parallel"). Höhere Werte belasten den Datastore mit entsprechend mehr gleichzeitigen Lesezugriffen. Gilt nicht für Container.
- **Management-Netz** (statisch, kein DHCP): Interface/Bridge, optionale VLAN-ID und ein IP-Bereich (von–bis). Je Helfer eine IP; sind alle belegt, wartet die Queue. Das Sandbox-Netz spricht nie nach außen, daher ohne Gateway und immer mit /24.
- **Sandbox-Bridge**: eine portlose, VLAN-aware Bridge (Default `vmbr9`, MTU 1500), die die App idempotent per SSH anlegt — der Traffic verlässt den Host nie. Die NICs der restaurierten VM werden darauf fest auf MTU 1500 gesetzt, damit auch eine Quell-VM mit Jumbo Frames (`mtu=9000`) startet. Vor dem Start entfernt die App außerdem PCI-Passthrough (`hostpciN`) sowie CPU- und RAM-Affinität (`affinity`, `numaN` mit `hostnodes`): Der Restore-Host hat eine andere CPU, die gepinnten Kerne bzw. NUMA-Knoten gibt es dort womöglich nicht. `numa: 1` (NUMA-Emulation ohne Host-Bindung) bleibt.

### Betrieb

Eine globale Single-Slot-Queue arbeitet fällige, aktivierte VMs nacheinander ab (nie zwei aktive Tests gleichzeitig). Der **Turnus** ist zugleich das Fälligkeits-Intervall (Monat/Quartal/Halbjahr/Jahr → 30/91/182/365 Tage); die frühere kriterialitätsbasierte Einstufung entfällt. Vor jedem Lauf prüft der Scheduler, ob die VM in den freien Platz passt — **Disk** auf dem Ziel-Storage und **RAM** des Hosts. Vom RAM bleiben dem Host immer 10 % reserviert, mindestens 10 GB; passt eine VM gerade nicht, wird sie übersprungen und die nächste probiert (kein Dauer-Rappeln — ein Durchlauf endet, sobald nichts mehr passt, und wird beim nächsten Sync erneut versucht). Restore-Phase ohne festes Timeout: Abbruch nur bei Task-Fehler oder echtem Hänger (adaptiver Backstop). Ergebnis `passed`/`limited` setzt die Fälligkeits-Uhr zurück, `failed`/`error` nicht (Retry-Kadenz, Default 1 Woche) und löst eine Benachrichtigung aus. Optional bleibt eine fehlgeschlagene Umgebung **gehalten** zum manuellen Testen; mehrere Holds koexistieren (durch RAM/Disk begrenzt). Live-Fortschritt (Prozent, ETA, Durchsatz) und die Host-Kapazität (RAM-Balken, Ring je Image-Storage) stehen unter `/restore`; die Menüleiste färbt das Restore-Icon nach Queue-Zustand (grün/gelb/rot, animiert bei laufendem Restore).

**Wie der Test die Adresse der VM findet.** Ohne fest eingetragene IP in dieser Reihenfolge: (1) Der Gast-Agent der wiederhergestellten VM meldet sie. (2) Solange kein Agent antwortet, die Adresse, die die VM im Testnetz selbst benutzt: Der Helfer-Container hört auf seinem Sandbox-Anschluss alle ARP-Pakete mit und merkt sich je Netzwerkkarte (MAC aus der VM-Konfiguration) die Adresse – beim Hochfahren der Karte und bei jeder Suche nach Gateway oder Nachbarn. Das braucht keinen Agent in der VM, kein DHCP und funktioniert unterhalb jeder Firewall im Gast; der Helfer sendet dafür nichts und hört nie am Management-Anschluss. (3) Bis dahin die Adresse aus dem DHCP des Helfers. Eine gehörte Adresse kommt ohne Netzgröße; der Helfer nimmt dann eine Nachbaradresse innerhalb eines /30 als eigene, die in jedem echten Subnetz der VM liegt. Der Tooltip des Status nennt, wann welche Adresse gehört oder gemeldet wurde.

**EFI-Disk passt nicht zur Konfiguration.** Vor dem Restore vergleicht Backup Sentinel das Firmware-Format laut Konfiguration im Backup (`efitype`, ohne Angabe 2m) mit der Größe der gesicherten EFI-Disk (2m: 128 KiB, 4m: 528 KiB). Eine ältere Firmware startet auf einem solchen Widerspruch womöglich noch, eine neuere bleibt vor dem ersten Bild stehen. Die Test-VM bekommt deshalb vor dem Start eine frische EFI-Disk im Format der Konfiguration und wird dann normal geprüft; der Tooltip des Laufs nennt den Befund. Ein grüner Test heißt hier: Das Backup ist nach diesem Handgriff startfähig. Abhilfe an der echten VM: im Wartungsfenster die EFI-Disk entfernen und im Format der Konfiguration neu anlegen.

**Eigenes CPU-Modell.** Nutzt eine VM ein eigenes CPU-Modell des Quell-Clusters (`cpu: custom-…`, definiert in dessen `/etc/pve/virtual-guest/cpu-models.conf`), kennt der Restore-Host es nicht: PVE verwirft die Zeile und würde die VM als `kvm64` starten, womit die Firmware eines Gasts vor dem ersten Bild hängen kann. Backup Sentinel startet eine solche Test-VM mit `host`; der Tooltip des Laufs nennt das ersetzte Modell. Standardtypen bleiben unverändert.

**VLAN der VM (seit v4.47.0 von selbst erkannt).** Taggt eine VM ihr Interface selbst (eine Firewall mit dem WAN auf `vtnet0.2001`), sendet sie ihre Pakete mit diesem Tag. Ist in den Restore-Einstellungen der VM kein VLAN eingetragen, tragen die Ports der VM und des Helfers im Testnetz alle VLANs, das eigene der Umgebung bleibt ungetaggt (bei der VM über `trunks`; beim Helfer nach dessen Start direkt auf der Bridge per `bridge vlan add`, weil die Netzwerkzeile eines Containers keine VLAN-Bereiche annimmt). Der Helfer hört die ARP-Pakete der VM samt Tag, legt sich eine eigene Schnittstelle in diesem VLAN an (`sbx.<VLAN>`) und prüft die VM darüber; der Tooltip des Laufs nennt das VLAN bei der gehörten Adresse. Ein wiederhergestellter Container wird seit v4.54.4 genauso gehört: Seine Ports im Testnetz werden nach dem Start ebenfalls direkt auf der Bridge für alle VLANs geöffnet, und die gehörte Adresse steht mit ihrem VLAN im Log; nennt seine Konfiguration keine Adresse, ist die gehörte die des Tests. Ein eingetragenes VLAN gilt weiter und nimmt den bisherigen Weg (Helfer als Access-Port in diesem VLAN). Lehnt der Restore-Host den Trunk ab, läuft der Test ohne Erkennung wie zuvor; die Schnittstelle im Helfer braucht das Kernel-Modul `8021q` des Hosts, das Backup Sentinel vor dem Anlegen des Helfers lädt.

**DNS-Absage und Zeitantwort (bei jedem Test).** Im abgeschotteten Testnetz erreicht keine VM je einen Namens- oder Zeitserver; jede Anfrage liefe in ihren Timeout. Eine Firewall, die beim Start die Namen ihrer VPN-Gegenstellen auflöst, wartet so minutenlang. Deshalb gibt sich der Helfer-Container im Testnetz als das aus, was die VM für ihr Gateway oder ihren DNS-Server hält: Er beantwortet ihre ARP-Frage nach dieser Adresse mit seiner eigenen Netzwerkkarte und jede DNS-Anfrage, die dann bei ihm ankommt, sofort mit „gibt es nicht“ (NXDOMAIN) im Namen des gefragten Servers. Zeitanfragen (NTP), die so bei ihm ankommen, beantwortet er mit seiner eigenen Uhrzeit, damit eine VM, die beim Start auf ihre Uhr wartet, weiterkommt; das hilft nur, wenn der Zeitserver in der VM als Adresse eingetragen ist (ein Name wird ja abgesagt). Alles andere verwirft er weiter; nach draußen geht nichts. ARP-Fragen, mit denen die VM prüft, ob ihre *eigene* Adresse frei ist, bleiben unbeantwortet (sonst sähe sie einen Adresskonflikt), ebenso Adressen, die eine Karte im Testnetz schon als ihre genannt hat. Der Helfer antwortet nur am Sandbox-Anschluss. Der Tooltip des Status nennt, wie viele Namensanfragen beantwortet wurden.

**Screen der VM.** Während Hochfahren und Prüfung nimmt Backup Sentinel alle 5 Sekunden den Screen der wiederhergestellten VM auf: Der QEMU-Monitor schreibt ihn auf dem Restore-Host in eine Datei unter `/tmp`, die über die vorhandene SSH-Verbindung (root) geholt und sofort gelöscht wird. Die Karte des laufenden Tests zeigt das Bild und erneuert es; das letzte Bild bleibt beim Lauf (▣ in der Liste) und verschwindet mit ihm. Breite Screens werden auf höchstens 1024 Pixel ausgedünnt. Nur Admins sehen die Bilder – auf dem Screen kann stehen, was der Gast anzeigt. Container haben keinen Screen. Liefert der Host kein Bild, läuft der Test unverändert; das Log nennt den Grund einmal. Ein Container hat keinen Screen: Bei ihm liest Backup Sentinel stattdessen alle 5 Sekunden die letzten 40 Zeilen seines Logs seit dem Start (im Container per `pct exec`: das Journal, ohne Journal das System- oder Kernel-Log) und zeichnet sie als Bild im Aussehen einer Konsole, die neueste Zeile unten. Es steht an derselben Stelle wie der Screen einer VM und bleibt genauso am Lauf.

**Wann ein Test bestanden ist.** Sobald jeder verlangte Check (ICMP oder ARP, jeder TCP-Port) seit dem Start der VM mindestens einmal geantwortet hat – nicht notwendig in derselben Prüfrunde. Jede Runde prüft alle Ports gleichzeitig mit 2 Sekunden je Verbindung; ein Gast unter Last beantwortet eine Verbindung rechtzeitig und verpasst die nächste. Ein einmal grüner Check bleibt deshalb grün, mit der Zeit seiner ersten Antwort. Ein Dienst, der danach wieder ausfällt, wird nicht bemerkt.

**Wie lange ein Test wartet.** Das Prüffenster (Timeout je VM, sonst 5 Minuten) ist die Wartezeit für einen Gast, in dem sich nichts tut. Solange der Gast messbar arbeitet, beginnt es mit jedem Durchgang neu: Der Restore-Host meldet je VM die CPU-Last und die geschriebenen Plattenbytes; als Arbeit zählt ab einem halben CPU-Kern oder 1 MiB/s Schreiblast. So wird eine Windows-VM abgewartet, die beim ersten Start noch Updates fertig installiert und minutenlang nichts beantwortet. 30 Minuten nach dem Start-Befehl endet der Test in jedem Fall (ein längeres eigenes Fenster bleibt). Die Karte des laufenden Tests zeigt dann *VM arbeitet noch · höchstens …*; der Tooltip des Status nennt, bis wann der Gast arbeitete und mit welchen Werten.

**VMs und LXC-Container.** Beide Gasttypen werden getestet. Ein Container wird per `pct restore` auf einen container-fähigen Ziel-Storage (`content=rootdir`) wiederhergestellt, mit `pct start` gebootet und genau wie eine VM geprüft — Liveness (ICMP/ARP) plus die konfigurierten TCP-Ports (z. B. ein Corosync-**Qdevice** auf 5403). Container haben keinen QEMU-Agent, daher kommt ihre Live-IP aus der `netN`-Config (statische `ip=`, sonst das Sandbox-DHCP). In **Einstellungen → Restore-Server** ist jeder Ziel-Storage mit **VM** (hält VM-Disks, `content=images`) und/oder **CT** (hält Container-Rootfs, `content=rootdir`) markiert, damit der richtige pro Gasttyp angehakt werden kann. Die Verteilung der Disks über mehrere Storages bleibt VM-only.

### Restore-Tests und der Ablauf

Ist ein Datastore auf **aktiv** geschaltet (Ablauf, *Aktiver Betrieb*), startet ein **geplanter** Restore-Test, der von dort liest, erst, wenn der Ablauf es zulässt. Die Restore-Queue bleibt dieselbe: Sie fragt den Ablauf als **letzte** Prüfung vor dem Start (nach Disk-, RAM- und Benchmark-Prüfung) und kann dadurch nur warten, nie zusätzlich starten. Es gilt genau:

- **Zurückgehalten** wird ein wartender Lauf nur, wenn er geplant ist (`scheduled`), sein Quell-Datastore in diesem Moment auf *aktiv* steht (frisch aus der Datenbank gelesen) und der Ablauf „warten“ sagt.
- **Dry-Run:** Der Ablauf notiert nur, dass er warten würde („Dry-Run: würde warten“); der Test startet wie bisher.
- **Manuell gestartete Tests** werden nie zurückgehalten; auf einem aktiven Datastore steht in der Entscheidungsliste „Manuell gestartet trotz: …“.
- Steht kein Datastore auf Dry-Run oder aktiv, oder ist der Quell-Datastore aus oder nicht zuordenbar, verhält sich die Queue genau wie bisher.

Ein Restore-Test **wartet**, wenn sein Datastore gerade nicht lesbar ist, der Ablauf global gestoppt oder pausiert ist, der PBS in Wartung ist, auf dem Datastore eine Garbage Collection läuft (oder gerade gestartet wurde), ein Prune derselben Gruppe läuft, eine **fällige GC** auf dem sonst freien Datastore zuerst dran ist, ein **langsamer** Datastore schon etwas Schweres ausführt, oder auf einem freien **langsamen** Datastore ein **fälliges Verify** zuerst dran ist. Auf einem aktiven Datastore wartet er außerdem, solange der Stand des Ablaufs älter als 3 Minuten ist oder die Prüfung fehlschlägt (sicherer Zustand); Tests aus anderen Datastores laufen dann wie bisher.

**Priorität:** Backup > Sync > Verify > Restore-Test > GC – mit einer Ausnahme gegen Verhungern: Eine fällige GC auf einem sonst freien Datastore geht vor. Auf einem langsamen Datastore kommt ein Restore-Test erst dran, wenn dort kein Verify mehr starten kann (bis v4.55 nahm der wartende Test die Lücke zwischen zwei Verifies); auf einem schnellen laufen beide nebeneinander. Backups starten immer, auch neben einem Restore-Test. Der Ablauf bricht nie einen Restore-Test ab und bricht auch nichts für einen ab.

**Ein laufender Restore-Test belegt seinen Datastore**, solange er vom PBS liest (bis die Wiederherstellung kopiert ist, auch zwischen den Disks eines Gasts mit mehreren Disks; Booten und Prüfen belegen nichts): Währenddessen startet dort keine GC, auf einem langsamen Datastore kein Verify, und die Gruppe des getesteten Gasts wird nicht geprunt.

**Mit Backup Sentinels eigenen Backups** (ein Cluster auf *aktiv*): Auf einem **langsamen** Datastore wartet ein Test, solange dort ein Backup schreibt (laufend, in derselben Minute gestartet oder gerade beendet, solange Backup Sentinel noch dessen Ergebnis abholt, höchstens 5 Minuten); auf einem normalen Datastore startet er neben den Backups. Die Wartezeit ist durch das Nachtfenster begrenzt: Außerhalb startet kein neues Backup, der Test läuft also spätestens, wenn die Backups der Nacht in diesen Datastore durch sind. Ein laufender Restore-Test hält nie ein Backup auf (er belegt keinen Backup-Platz und keinen Node) und keinen Pull; er hält nur die GC auf seinem Datastore, ein neues Verify auf einem langsamen Datastore und den Prune seiner eigenen Gruppe zurück.

**Mit Backup Sentinels eigenen Pulls** (eine Route auf *aktiv*): Ein Pull geht vor einem Restore-Test. Auf einem **langsamen** Datastore wartet ein Test, solange ein Pull aus ihm liest oder in ihn schreibt (laufend, in derselben Minute gestartet oder gerade beendet und noch nicht abgeschlossen, höchstens 5 Minuten); auf einem normalen Datastore startet er neben dem Pull. Ein laufender Restore-Test hält nie einen Pull auf: Auf einem langsamen Datastore läuft der Pull neben ihm, und der nächste Test wartet. Die Wartezeit ist durch die Fenster der Route (außerhalb startet kein Pull) und einen Pull je Gast und Zyklus begrenzt. PBS zeigt die Quellseite eines Pulls als `reader`-Aufgabe; Backup Sentinel hält sie nicht für einen Restore (ein offener eigener Pull aus diesem Datastore und dieser Gruppe oder ein laufender Sync aus diesem Datastore); der Pull selbst hält die Quelle belegt.

**Stündliche Backups** (alle N Stunden tagsüber) sind hier Backups wie alle anderen. Laufen auf einem langsamen Datastore den ganzen Tag Backups und Pulls (N = 1, viele Gäste), startet ein geplanter Test, der seit **12 Stunden** in der Queue steht, trotzdem neben ihnen (nie neben einem Verify, einer GC, einem anderen Restore oder einem Prune seiner Gruppe). Pulls behalten ihre Regel: Sie bekommen die Lücken zwischen zwei Takten und nach den Backups der Nacht.

Sichtbar ist das an drei Stellen: im Lauf-Kasten der Cluster-Seite (Spur *Restore-Tests* mit den gelaufenen Tests; zurückgehaltene Tests stehen dort nicht, weder im Diagramm noch als Zeilen der Tabelle – wie Backups und Verifys, die auf ihre Reihe warten), in der Wartungsampel des PBS (ein startbarer Test zählt als „steht an“, ein wartender wird ohne Farbe gelistet) und auf der Restore-Seite unter dem wartenden Lauf („Wartet auf den Ablauf: GC läuft auf …“). Hält der Ablauf einen geplanten Test 24 Stunden zurück, kommt eine Meldung (einmal je Lauf). Die Queue, ihre Pause, die Selbstheilung und der Watchdog sind unverändert.

**Hinweis:** Der Restore-Host muss den PBS so nennen, wie Backup Sentinel ihn kennt – als registrierte PBS-Verbindung oder einen ihrer Aliase (Einstellungen → Verbindungen). Sonst werden seine Tests nicht vom Ablauf gesteuert; das Log meldet das einmal („add the restore host's name as an alias“).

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
