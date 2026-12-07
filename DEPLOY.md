# STEImmo deployen

Diese Anleitung beschreibt den Produktionsrollout auf Ubuntu ARM64 mit Docker Compose, einer eigenen OCI-Registry und dem vorhandenen Caddy. Serveränderungen, der erste Release und echter E-Mail-Versand brauchen eine Betriebsfreigabe.

## 0. Release bereitstellen

Auf dem Build-Rechner einen sauberen Checkout des gewünschten Commits und einen Buildx-Builder mit Unterstützung für `linux/arm64` verwenden. Das geht nativ auf ARM64 oder mit einem entsprechend eingerichteten Builder, etwa mit QEMU auf x86. Vor dem Build mit `docker buildx inspect --bootstrap` prüfen, ob `linux/arm64` in der Plattformliste steht. [Docker-Dokumentation zu Multi-Plattform-Builds](https://docs.docker.com/build/building/multi-platform/) Die Registry-Adresse im Beispiel durch die eigene Registry ersetzen, dort mit Schreibrechten anmelden und das ARM64-Image veröffentlichen.

```bash
steimmo_commit=$(git rev-parse HEAD)
steimmo_repository=registry.example.org/immobilien/steimmo
docker buildx build --platform linux/arm64 --target runtime \
  --label "org.opencontainers.image.revision=$steimmo_commit" \
  --tag "$steimmo_repository:$steimmo_commit" --push .
docker buildx imagetools inspect "$steimmo_repository:$steimmo_commit"
```

Den angezeigten Digest zusammen mit dem vollständigen Commit in den Release-Nachweis übernehmen. Für das Deployment die Referenz `registry.example.org/immobilien/steimmo@sha256:<digest>` verwenden. Dem Betreiber für denselben Commit die Dateien `ops/bootstrap-server.sh`, `ops/proxy-source.sh`, `ops/caddy-steimmo.caddy`, `ops/deploy.sh`, `docker/compose.prod.yaml` und `docker/.env.prod.example` mit diesen relativen Pfaden bereitstellen. Das Release-Verzeichnis auf dem Zielserver muss für `deploy` lesbar sein.

## 1. Zielserver vorbereiten

Für die Produktion einen eigenen Docker-Host verwenden, zum Beispiel eine separate Ubuntu-ARM64-VM. Vor dem Bootstrap prüfen, ob auf dem Zielhost bereits eine STEImmo-Demo läuft. Dazu `docker compose ls --all` prüfen und bei einem vorhandenen aktiven Release `/srv/steimmo/current/mode.txt` lesen. Bei `demo` oder unklarer Zuordnung zuerst eine getrennte Zielumgebung bereitstellen oder einen gesondert freigegebenen Umstieg planen. Ein anderer Ordner auf demselben Docker-Host reicht für den Parallelbetrieb nicht, weil beide Umgebungen den Compose-Projektnamen `steimmo` und Port 8010 verwenden.

Docker Engine und das Compose-Plugin bereitstellen. Architektur mit `uname -m` prüfen und sicherstellen, dass der interne Port 8010 frei ist. Mit den Betriebsdateien aus dem vorgesehenen Release als Administrator ausführen.

```bash
bash ops/bootstrap-server.sh deploy
```

Das Skript legt Verzeichnisse unter `/srv/steimmo`, das Produktionsnetzwerk und benannte Volumes an. Bei einer privaten Registry meldet sich `deploy` mit einem Lesezugang per `docker login REGISTRY` an. Das Image vor der Proxy-Messung als `deploy` per Digest laden, damit es dem Docker-Dienst bereits vorliegt.

## 2. Django-Konfiguration und Produktions-Env anlegen

`docker/compose.prod.yaml` setzt `DJANGO_SETTINGS_MODULE=config.settings_production`. [config/settings_production.py](config/settings_production.py) und die Basisdatei `config/settings.py` kommen bereits im Release-Image mit. Die standortspezifischen Werte werden in `/srv/steimmo/shared/.env` eingetragen. Bei der Erstinstallation den folgenden Befehl vom Stammverzeichnis der bereitgestellten Release-Dateien auf dem Zielserver ausführen. Die Vorlage liegt dort unter `docker/.env.prod.example`.

```bash
sudo -u deploy bash -c '
  set -o noclobber
  umask 077
  cat > /srv/steimmo/shared/.env
' < docker/.env.prod.example
```

Der Kopierbefehl bricht ab, wenn die Zieldatei bereits existiert. Bei einer bestehenden Installation die vorhandene Datei bearbeiten. Alle Platzhalter ersetzen. Für Django und PostgreSQL getrennte Geheimnisse erzeugen, etwa je einmal mit `openssl rand -hex 32`. Bei einer vorhandenen Datenbank die gültigen Zugangsdaten und bisherigen Volume-Namen übernehmen.

| Einstellung | Wert festlegen |
| --- | --- |
| `DJANGO_SECRET_KEY`, `DJANGO_DEBUG` | Eigenständiges Produktionsgeheimnis und `0` für Debug. |
| `DJANGO_ALLOWED_HOSTS`, `DJANGO_CSRF_TRUSTED_ORIGINS` | Öffentlicher Domainname bzw. vollständiger HTTPS-Ursprung. Den für den Release-Check verwendeten Ursprung zuerst angeben, ohne Pfad und ohne abschließenden Schrägstrich. |
| `STEIMMO_BIND_IP`, `DJANGO_LOGIN_THROTTLE_TRUSTED_PROXY_IPS` | Interne Docker-Host-Adresse für Caddy und anschließend dessen gemessene Quell-IP aus Schritt 3. |
| `DJANGO_SECURE_HSTS_SECONDS` | Mit `0` beginnen. Nach erfolgreicher HTTPS-Abnahme die freigegebene Dauer in Sekunden setzen. |
| `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` | Datenbankname, technischer Benutzer und Passwort. |
| `POSTGRES_VOLUME_NAME`, `MEDIA_VOLUME_NAME`, `TZ` | Eindeutige persistente Volumes und vorgesehene Zeitzone. |
| `DJANGO_EMAIL_HOST`, `DJANGO_EMAIL_PORT`, `DJANGO_EMAIL_USE_TLS` | SMTP-Server, Port und TLS gemäß Anbieter. |
| `DJANGO_EMAIL_HOST_USER`, `DJANGO_EMAIL_HOST_PASSWORD`, `DJANGO_DEFAULT_FROM_EMAIL` | Relay-Zugang gemäß Anbieter und freigegebener Standardabsender. |
| `DJANGO_CALLBACK_RECIPIENTS` | Empfänger für Rückrufwünsche. Vor Aktivierung der Funktion konfigurieren. |
| `DJANGO_DECISION_NOTIFICATION_ORIGIN` | Für den Erinnerungsversand erforderlich. Öffentlicher HTTPS-Ursprung ohne Pfad, etwa `https://steimmo.example.org`. |

Eigene Volume-Namen vor dem ersten Release mit `docker volume create VOLUME_NAME` bereitstellen. `VOLUME_NAME` jeweils durch den in der Env eingetragenen PostgreSQL- oder Media-Volume-Namen ersetzen. Bei einer bestehenden Installation die vorhandenen Datenträger übernehmen. Der Bootstrap erstellt die beiden Standard-Volumes.

## 3. DNS, Caddy und Proxy-Vertrauen einrichten

1. Die öffentliche Domain im DNS auf den Zielserver zeigen lassen und die Erreichbarkeit von 80/TCP und 443/TCP sicherstellen. In der Produktions-Env denselben Host und HTTPS-Ursprung eintragen.
2. Den vorhandenen Caddy-Dienst um den schreibgeschützten Mount `/srv/steimmo/public:/srv/steimmo/public:ro` ergänzen. Den Site-Block aus [ops/caddy-steimmo.caddy](ops/caddy-steimmo.caddy) in das vorhandene Caddyfile übernehmen. `steimmo.example.org` durch die öffentliche Domain und die Proxy-Adresse bei Bedarf durch den Wert aus `STEIMMO_BIND_IP` mit Port 8010 ersetzen. Die Konfiguration der anderen Sites beibehalten.
3. Im Verzeichnis des Caddy-Stacks beide Konfigurationen prüfen. Den Namen des laufenden Caddy-Containers und bei Bedarf den Caddyfile-Pfad anpassen. Erst nach erfolgreicher Prüfung den Caddy-Dienst mit dem neuen Mount neu erstellen. Bei einem späteren reinen Caddyfile-Update genügt nach der Validierung ein Reload.

```bash
caddy_container=CADDY_CONTAINER
docker compose config --quiet &&
  docker exec -i "$caddy_container" caddy validate --config - --adapter caddyfile < Caddyfile &&
  docker compose up -d --no-deps --force-recreate caddy
```

Anschließend als Administrator mit dem **aktuellen** Caddy-Containernamen die vom Webcontainer gesehene Proxy-IP messen. Die Bind-Adresse muss dem Wert aus der Produktions-Env entsprechen. Den Beispiel-Digest durch die vollständige Referenz des zuvor geladenen Images ersetzen.

```bash
bash ops/proxy-source.sh CADDY_CONTAINER 172.17.0.1 \
  'registry.example.org/immobilien/steimmo@sha256:<digest>'
```

Die Ausgabe in `DJANGO_LOGIN_THROTTLE_TRUSTED_PROXY_IPS` eintragen. Nach einer späteren Neuerstellung des Proxys die Adresse erneut prüfen.

## 4. Release auf dem Server ausrollen und abnehmen

Nach Betriebsfreigabe als `deploy` im Stammverzeichnis der bereitgestellten Release-Dateien ausführen. Bei der Eingabe den Digest des für genau diesen Commit bereitgestellten ARM64-Images verwenden.

```bash
(
  set -e
  steimmo_root=/srv/steimmo
  read -r -p 'Vollständiger Commit aus dem Release-Nachweis: ' steimmo_commit
  [[ $steimmo_commit =~ ^[a-f0-9]{40}$ ]] || exit 1
  steimmo_release="$steimmo_commit-$(date +%s)-$$"
  read -r -p 'Vollständige Registry-Image-Referenz mit Digest: ' steimmo_image
  steimmo_incoming="$steimmo_root/incoming/$steimmo_release"

  mkdir -m 700 -- "$steimmo_incoming"
  cp -- docker/compose.prod.yaml ops/deploy.sh "$steimmo_incoming/"
  bash "$steimmo_incoming/deploy.sh" "$steimmo_root" "$steimmo_release" \
    "$steimmo_image" "$steimmo_commit" production
)
```

Das Release-Skript sichert bei Updates PostgreSQL und Media vor der Migration. Anschließend sammelt es statische Dateien und prüft die HTTPS-Erreichbarkeit. Commit, Image-Digest, Vorgängerrelease, Sicherungsreferenz, Migrationsergebnis und die Ergebnisse der Prüfungen für Startseite, `/health/` und Static-Dateien zum Release ablegen.

Im Fehlerfall Phase und Ursache festhalten. Vor einem Image-Rollback die Schemakompatibilität prüfen. Ein Datenbank- oder Media-Restore erfordert eine eigene Freigabe.

Als `deploy` auf dem Zielserver die folgende Funktion im Terminal definieren. Sie verwendet das aktive Release und dessen Image-Digest.

```bash
steimmo_manage() (
  set -e
  release=$(realpath -e /srv/steimmo/current)
  if [[ $(cat "$release/mode.txt") != production ]]; then
    printf 'Das aktive Release ist nicht als Produktion ausgewiesen.\n' >&2
    return 1
  fi
  export STEIMMO_ENV_FILE=/srv/steimmo/shared/.env
  STEIMMO_IMAGE=$(cat "$release/image.txt")
  export STEIMMO_IMAGE
  docker compose --project-name steimmo --env-file "$STEIMMO_ENV_FILE" \
    --file "$release/compose.prod.yaml" exec -T web python manage.py "$@"
)

steimmo_manage deployment_preflight
steimmo_manage check --deploy
```

## 5. Betriebscheckliste für den Produktionsrollout

Issue #194 beschreibt die Betriebsaufgaben vor dem ersten produktiven Datenbestand. Für jeden Punkt trägt der Betrieb die zuständige Person, die konkrete Entscheidung, die Freigabe und das Datum ein. Nach der Umsetzung kommt ein Link zum Abnahmenachweis hinzu. Technische Sollwerte und Ablageorte dürfen dokumentiert werden. Geheimwerte gehören in die jeweils geschützte Ablage.

### Konfiguration vor dem ersten Release

| Bereich | Zu dokumentieren | Abnahmenachweis |
| --- | --- | --- |
| PostgreSQL | Datenbankname, technischer Benutzer, interne Adresse, persistentes Volume und geschützter Ablageort des Passworts | Anwendung verbindet sich mit dem vorgesehenen Konto. PostgreSQL hat keinen veröffentlichten Host-Port. |
| Django und Secrets | Produktionsprofil `config.settings_production`, `DJANGO_DEBUG=0`, Ablageort des eigenständigen `DJANGO_SECRET_KEY` und der Deploy-Zugangsdaten, jeweils mit verantwortlicher Person | Produktionsprüfung erfolgreich. Server-Env gehört `deploy` und hat Modus `0600`. |
| SMTP | Host, Port, Verschlüsselung, Relay-Authentifizierung, Standardabsender und Nachweis der Absender- bzw. Domainfreigabe | Nach Freigabe Registrierung und Mitarbeiter-MFA mit einem Testempfänger prüfen. |
| Domain und Proxy | DNS-Ziel, `DJANGO_ALLOWED_HOSTS`, `DJANGO_CSRF_TRUSTED_ORIGINS`, interne Bind-Adresse, gemessene Caddy-Quell-IP, Cookie-Einstellungen und HSTS-Entscheidung | HTTPS, sichere Cookies und die Client-IP-Erkennung über die tatsächliche Proxy-Kette prüfen. #133, #134 |
| Dateien | Media-Volume, Schreibrechte des Runtime-Benutzers, Static-Pfad, Größenlimits in Anwendung und Proxy sowie zulässige Dateitypen je Upload | Static-Datei öffentlich abrufen. Berechtigten Zugriff auf private Dateien sowie Ablehnung unberechtigter Abrufe und ungültiger Uploads prüfen. |
| Feste Vorgaben | Anmeldesperre mit Schwelle und Dauer, Gültigkeitsdauer je Code, Sprache und Anwendungszeitzone | Freigegebene Werte mit Code und Produktionskonfiguration abgleichen. |
| Erstzugang | Verfahren zur sicheren Übergabe, vorgesehene Rolle und Rechte des ersten Verwaltungskontos sowie Trennung von Produktion, Demo und Entwicklung | Anmeldung, MFA und Zugriff mit der vorgesehenen Rolle prüfen. Demo-Daten und Demo-Mailbetrieb separat prüfen. #144 |

Die [Env-Vorlage](docker/.env.prod.example) ist die Referenz für Variablennamen. Die Produktionsdatei liegt unter `/srv/steimmo/shared/.env`. Technische Mail- und Sicherheitsvorgaben werden durch den Betrieb gepflegt. #184, #196

### Ersten Benutzerverwalter anlegen

Nach erfolgreicher Release-Abnahme mit der Funktion aus Schritt 4 das erste Verwaltungskonto erstellen. Die drei Beispielangaben durch die freigegebenen Kontodaten ersetzen. Das Anfangspasswort wird verdeckt eingelesen und über die Standardeingabe an Django übergeben.

```bash
(
  set +x
  read -r -s -p 'Anfangspasswort: ' steimmo_initial_password || exit 1
  printf '\n'
  printf '%s\n' "$steimmo_initial_password" | steimmo_manage shell -c '
from sys import stdin
from django.core.management import call_command

call_command(
    "create_initial_user_manager",
    email="verwaltung@example.org",
    first_name="Vorname",
    last_name="Nachname",
    password=stdin.readline().rstrip("\n"),
)
'
)
```

Das Anfangspasswort sicher an die zuständige Person übergeben und Anmeldung, Mitarbeiter-MFA sowie die Rechte der Benutzerverwaltung prüfen.

### Laufender Betrieb

| Thema | Pflichtangaben und Nachweis |
| --- | --- |
| Backups | Verantwortliche Person, Rhythmus, geschütztes Sicherungsziel und Aufbewahrung für PostgreSQL und Media. Eigenständige Sicherungen zusätzlich zu den Volumes vorsehen. Für beide Datenquellen einen Restore in einer getrennten Testumgebung mit Datum und Ergebnis nachweisen. |
| Rotation | Zuständigkeit, geschützter Ablageort und Ablauf für Änderungen an Konfiguration, Secrets und Zugangsdaten dokumentieren. |
| Aufbewahrung | Fachlich freigegebene Vorgaben separat für Bewerbungen, Dokumente, Übergabeprotokolle und technische Logs festhalten. Fehlende Entscheidungen als offen führen. Automatische Löschung und automatischer Restore liegen außerhalb dieses Rollout-Auftrags. |
| Benachrichtigungen | Erst nach Umsetzung und Freigabe von Ablauf, Erinnerungen und Verwaltungszusammenfassung den gemeinsamen Django-Management-Command einplanen. Dann Command und Argumente, Zuständigkeit, Takt, Zeitzone, Schutz vor parallelen Läufen, Vorschau ohne Versand und Fehlernachweis dokumentieren. Demo bleibt ohne echten Versand. #200, #203, #204 |

### Erinnerungsversand prüfen und freigeben

Mit der in Schritt 4 definierten Funktion zuerst die Vorschau ausführen. Sie versendet keine E-Mails.

```bash
steimmo_manage remind_open_steps
```

Für Links in den E-Mails setzt der Betrieb `DJANGO_DECISION_NOTIFICATION_ORIGIN` in `/srv/steimmo/shared/.env` auf den öffentlichen HTTPS-Ursprung und übernimmt die aktualisierte Umgebung beim nächsten freigegebenen Release. Der Versand erfordert außerdem einen aktiven SMTP-Zugang. Erst nach Betriebsfreigabe den Versand ausführen und den regelmäßigen Lauf einrichten.

```bash
steimmo_manage remind_open_steps --send
```
