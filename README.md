# ChronoLog

Zeiterfassungsapplikation für tägliche Arbeitszeiten, Absenzen und das persönliche Zeitkonto (Über-/Minusstunden) basierend auf konfigurierbaren Soll-Arbeitszeiten (**Chronos**).

![Python](https://img.shields.io/badge/Python-3.11%2B-blue)
![Flask](https://img.shields.io/badge/Flask-3.1-green)
![DuckDB](https://img.shields.io/badge/DuckDB-2.0-yellow)
![License](https://img.shields.io/badge/license-MIT-green)

## Features

- **Zeiterfassung** pro Monat mit flexibler Zeiteingabe (`8:00`, `800`, … → `08:00`)
- Mehrere Einträge pro Tag, Überlappungsprüfung, optionale Beschreibung
- **Zeitkonto**: Vormonat − Sollstunden/Monat + erfasste Stunden (inkl. Absenzen)
- **Absenzen** (eintägig mit Stunden oder mehrtägig mit Soll pro Tag)
- **Chronos-Konfiguration** (Soll pro Arbeitstag + wiederkehrende/einmalige Spezialtage)
- Benutzer- und Admin-Rollen, Sessions mit Idle- und Hard-Timeout
- Anmeldung mit Passkey (WebAuthn) zusätzlich zum Passwort
- Monat abschliessen / wieder öffnen
- DuckDB-Persistenz mit automatischen, datenverlustfreien Migrationen beim Start

## Tech-Stack

| Komponente   | Technologie                          |
|-------------|--------------------------------------|
| Backend     | Python 3, Flask                      |
| UI          | Jinja2, HTMX, Tailwind CSS (CDN)     |
| Datenbank   | DuckDB                               |
| Passwörter  | bcrypt                               |
| Config      | YAML (`config.yaml`)                 |
| Deployment  | Docker / Docker Compose              |

## Schnellstart (lokal)

```bash
# Repository klonen und in das Verzeichnis wechseln
cd zeiterfassung

# Virtuelle Umgebung
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate

# Abhängigkeiten
pip install -r requirements.txt

# Starten
python main.py
```

Anschliessend im Browser: **http://localhost:8080**

Detaillierte Anleitung: [INSTALL.md](INSTALL.md)

### Erster Benutzer

Solange noch kein Benutzer existiert, ist die **Registrierung freigeschaltet**.  
Der **erste** registrierte Benutzer wird automatisch **Administrator**.

Empfohlener Ablauf danach:

1. Unter **Admin → Chronos** eine Konfiguration anlegen (z. B. 8.0 h/Tag, Feiertage)
2. Unter **Einstellungen** Chronos, Startmonat/-jahr und initiales Zeitkonto setzen
3. Mit der Zeiterfassung beginnen

## Docker

```bash
docker compose up -d --build
```

Oder manuell:

```bash
docker build -t chronolog:latest .
docker run -d --name chronolog -p 8080:8080 -v chronolog-data:/data chronolog:latest
```

Ausführlich: [INSTALL-DOCKER.md](INSTALL-DOCKER.md)

## Konfiguration

`config.yaml` (gleicher Ordner wie `main.py`, alternativ `-c /pfad/zur/config.yaml`):

```yaml
db_file: data/chronolog.db
allow_user_registration: false
session_timeout_idle_min: 120   # Minuten ohne Aktivität → Logout
session_timeout_hard_min: 600   # Absolute Session-Dauer
web_port: 8080
trust_proxy: false        # true nur hinter einem Reverse Proxy
webauthn_rp_id: localhost
webauthn_origins:
  - http://localhost:8080
```

| Parameter | Bedeutung | Default |
|-----------|-----------|---------|
| `db_file` | Pfad zur DuckDB-Datei | `chronolog.db` |
| `allow_user_registration` | Selbstregistrierung erlauben | `false` |
| `session_timeout_idle_min` | Idle-Timeout (Minuten) | `120` |
| `session_timeout_hard_min` | Hartes Timeout (Minuten) | `600` |
| `web_port` | HTTP-Port | `8080` |
| `trust_proxy` | `X-Forwarded-Proto` und Client-Adresse vom Proxy übernehmen | `false` |
| `webauthn_rp_id` | Hostname für Passkeys, ohne Schema und Port. Keine IP | `localhost` |
| `webauthn_origins` | Öffentliche Origins, die der Browser sieht | `http://localhost:8080` |

### Passkeys

In den Einstellungen kann ein Benutzer bis zu 10 Passkeys hinterlegen und sich danach ohne Benutzername anmelden. Das Passwort bleibt immer ein zweiter Weg.

Lokal die Seite über `http://localhost:8080` öffnen. Eine IP-Adresse, auch `127.0.0.1`, ist keine gültige RP ID.

Hinter einem Reverse Proxy, der TLS beendet, die öffentliche Origin eintragen und `trust_proxy: true` setzen. Damit stimmt die Client-Adresse für das Login-Limit, das Session-Cookie erhält das Secure-Flag, und HSTS wird nur über HTTPS gesendet.

```yaml
webauthn_rp_id: zeit.example.ch
webauthn_origins:
  - https://zeit.example.ch
trust_proxy: true
```

Weicht der Port im Browser vom Standard ab, gehört er in die Origin, zum Beispiel `https://zeit.example.ch:8443`.

Wer das Passwort noch kennt, meldet sich damit an und legt einen neuen Passkey an. Sind Passwort und alle Passkeys weg, setzt ein Administrator das Passwort zurück und kann die alten Passkeys in der Benutzerverwaltung entfernen. Einen Reset per E-Mail gibt es nicht.

### Absenzen im Voraus

Absenzen lassen sich auch in späteren Monaten und im nächsten Jahr erfassen, solange der Monat nicht abgeschlossen ist. Die Zeiterfassung bleibt auf den aktuellen Monat beschränkt, bis der Monat abgeschlossen ist.

### Backup

Ein Administrator kann unter Admin → Backup & Restore eine konsistente Kopie der laufenden Datenbank als einzelne `.duckdb`-Datei herunterladen. Der Download erfolgt per POST. Die Datei enthält Schema, Daten und Sequenzen.

Eine Wiederherstellung läuft in zwei Schritten: Datei hochladen und prüfen, dann nach Passwort- oder Passkey-Bestätigung und einer ausdrücklichen Checkbox einspielen. Vor dem Tausch entsteht eine Sicherung `chronolog.db.pre-restore-…` neben der Datenbank. Davon bleiben die drei neuesten. Danach sind alle Sitzungen beendet.

Automatische Backups stellt ein Administrator auf derselben Seite ein. Das Cron-Pattern hat fünf Felder: Minute, Stunde, Tag, Monat, Wochentag, zum Beispiel `0 2 * * *` für täglich um 02:00. Ein leeres Feld schaltet die automatischen Backups aus. Die Zeiten gelten in der Zeitzone des Servers bzw. Containers. Im Container setzt die Umgebungsvariable `TZ` diese Zone, zum Beispiel `TZ=Europe/Zurich`. Ohne `TZ` gilt die Zone des Hosts, oft UTC.

Die Dateien liegen im selben Verzeichnis wie die Datenbank, im Container also unter `/data`, mit Namen `chronolog-auto-JJJJMMTT-HHMMSS.duckdb`. Nach jedem erfolgreichen Lauf bleiben nur die neuesten N Dateien dieses Namensmusters. N ist einstellbar von 1 bis 100, Standard 3. Die laufende Datenbank, deren WAL und die Sicherungen vor einer Wiederherstellung werden dabei nicht gelöscht. Verpasste Läufe während einer Pause werden nicht nachgeholt.

### Impersonation

Ein Administrator kann in der Benutzerverwaltung zu einem anderen Konto wechseln. Die Sitzung bleibt das Admin-Konto, die Oberfläche zeigt die Daten des Ziel-Benutzers. Ein Banner beendet den Wechsel. Passwort und Passkeys des Ziel-Kontos lassen sich währenddessen nicht ändern. Start und Ende stehen im Log.

### Weitere Sprache

Die Oberfläche folgt `Accept-Language`. Ist keine passende Sprache dabei, gilt Englisch. Angemeldete Benutzer können unter Einstellungen eine feste Sprache wählen oder bei der Browsersprache bleiben.

Eine neue Sprache ist eine Datei `app/translations/<code>.json` mit denselben Schlüsseln wie `de.json` (die Schlüssel sind die deutschen Ausgangstexte). Der Dateiname ohne Endung ist der Sprachcode, zum Beispiel `fr.json`. Es ist kein weiterer Code nötig. Der Schlüssel `lang.<code>` ist der Eigenname der Sprache, zum Beispiel `Deutsch` oder `English`, und in jedem Katalog gleich.

## Projektstruktur

```
main.py                 # Einstiegspunkt (einzige .py im Root)
config.yaml             # Applikationskonfiguration
app/
  config.py             # YAML laden
  logger.py             # Farbiges Konsolen-Logging
  security.py           # Passwort, CSRF, Tokens
  db/                   # DuckDB, Migrationen, Repositories
  services/             # Fachlogik (Zeit, Absenzen, Auth, …)
  web/                  # Flask App, Routes, Helpers
templates/              # Jinja2 UI (Deutsch)
static/                 # CSS, JS, Login-Hintergrundbild
Dockerfile
docker-compose.yml
```

## Sicherheit (Kurz)

- Passwort-Hashing mit bcrypt, zusätzlich Passkeys (WebAuthn)
- Serverseitige Sessions (Cookie nur Session-ID, HttpOnly, SameSite)
- CSRF-Schutz bei zustandsändernden Requests
- Security-Header (CSP, X-Frame-Options, …)
- Parametrisierte SQL-Zugriffe

> Der mitgelieferte Flask-Server ist für Entwicklung und interne Nutzung gedacht. Für öffentliches Produktiv-Deployment empfiehlt sich ein WSGI-Server (z. B. Gunicorn) hinter einem Reverse Proxy.

## Dokumentation

| Datei | Inhalt |
|-------|--------|
| [INSTALL.md](INSTALL.md) | Installation mit Python venv |
| [INSTALL-DOCKER.md](INSTALL-DOCKER.md) | Docker Image & Compose |
| [project_doc/PROJECT.md](project_doc/PROJECT.md) | Fachliche Spezifikation & Annahmen |

## Lizenz

[MIT](https://opensource.org/licenses/MIT)
