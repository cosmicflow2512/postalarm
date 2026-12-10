# postalarm

Ein Container für Unraid, der öffentliche X-, Discord- und GBAtemp-Inhalte überwacht und bei Treffern per Pushover alarmiert.

- ein bestimmter **X/Twitter-Account** postet (eingebautes [RSSHub](https://docs.rsshub.app)),
- ein bestimmter **Discord-User** in ausgewählten Kanälen schreibt ([DiscordChatExporter](https://github.com/Tyrrrz/DiscordChatExporter)-CLI), oder
- ein überwachter **GBAtemp-Thread** neue oder bearbeitete Beiträge bzw. geänderte Anhänge enthält.

Alle Quellen sind optional. Der Alarm-Modus ist je Quelle einstellbar. Eine passwortgeschützte Weboberfläche ist verfügbar, standardmäßig aber deaktiviert und erst nach einer Portfreigabe erreichbar.

Nachfolger von `tweetalarm` und `discord-author-watcher`.

## Wichtige Einschränkungen

- **X:** Die RSSHub-Twitter-Route nutzt das Web-API eines echten Kontos (`auth_token`-Cookie). Das verstößt gegen die X-Nutzungsbedingungen, das Konto kann gesperrt werden. Einen Zweitaccount verwenden. Häufiges Polling erhöht das Risiko.
- **Discord:** Der Zugriff erfolgt mit einem **Discord-Benutzer-Token**. Automatisierte Benutzerkonten verstoßen laut [DiscordChatExporter-Dokumentation](https://github.com/Tyrrrz/DiscordChatExporter/blob/prime/.docs/Token-and-IDs.md) gegen Discords Nutzungsbedingungen, Sperrungen sind möglich. Es werden nur Nachrichten erfasst, auf die das Konto Zugriff hat.
- Beides ist Polling, nicht Echtzeit. Bei X kommt der RSSHub-Cache (`CACHE_EXPIRE`) zur Abfragezeit dazu. Bearbeitete oder gelöschte Discord-Nachrichten lösen keinen neuen Alarm aus. Threads müssen mit eigener ID eingetragen werden.

## Alarm-Modi

`X_MODE` und `DISCORD_MODE` getrennt (Standard: X `emergency`, Discord `normal`):

| Modus | Verhalten |
| --- | --- |
| `emergency` | Pushover Priority 2, wiederholt alle `EMERGENCY_RETRY` s bis zur Bestätigung oder bis `EMERGENCY_EXPIRE` |
| `burst` | `BURST_COUNT` Einzelnachrichten im Abstand `BURST_DELAY`, Priority `BURST_PRIORITY` |
| `high` | eine Nachricht, Priority 1 (umgeht Ruhezeiten in Pushover) |
| `normal` | eine Nachricht, Priority 0 |

Pushover-Grenzen laut [API-Doku](https://pushover.net/api): Retry mindestens 30 s, Expire höchstens 10800 s. Für iPhone in der Pushover-App kritische Hinweise erlauben, damit Emergency-Alarme Stummschalter und Fokus umgehen.

Zusätzlich gibt es Statusmeldungen: Wenn eine Quelle (ein X-Account oder ein Discord-Kanal) `FAIL_ALERT_THRESHOLD`-mal in Folge fehlschlägt, kommt eine Störungsmeldung mit Priority 1, nach Erholung eine Entwarnung.

## Unraid

```sh
mkdir -p /mnt/cache/appdata/postalarm /boot/config/plugins/dockerMan/templates-user
curl --fail --location \
  https://raw.githubusercontent.com/cosmicflow2512/postalarm/main/templates/my-postalarm.xml \
  -o /boot/config/plugins/dockerMan/templates-user/my-postalarm.xml
```

**Docker → Add Container → postalarm**, Pushover-Daten und mindestens eine Quelle eintragen, starten. Testalarm über den echten Alarmweg:

```sh
docker exec postalarm python3 /opt/postalarm/postalarm.py --test-alert x
docker exec postalarm python3 /opt/postalarm/postalarm.py --test-alert discord
```

### Umstieg von tweetalarm / discord-author-watcher

Werte automatisch übernehmen: Das Skript liest die Umgebungsvariablen der laufenden Container per `docker inspect` und trägt sie ins postalarm-Template ein. Ein vorhandenes Template wird vorher als `.bak` gesichert. Geheimnisse werden nicht ausgegeben, nur als übernommen markiert. Bei unterschiedlichen Pushover-Daten gewinnt tweetalarm, der Unterschied wird gemeldet. `TEST_ON_START` wird nicht übernommen.

```sh
docker inspect tweetalarm discord-author-watcher | \
  docker run --rm -i --entrypoint python3 \
    -v /boot/config/plugins/dockerMan/templates-user:/templates \
    ghcr.io/cosmicflow2512/postalarm:latest /opt/postalarm/migrate.py /templates/my-postalarm.xml
```

Danach in Unraid **Add Container → postalarm** wählen, bei einem bestehenden Container **Edit**. Die Felder sind dann vorausgefüllt.

Alte Variablennamen funktionieren weiter: `ACCOUNTS`, `MODE`, `POLL_INTERVAL`, `INCLUDE_RETWEETS`, `INCLUDE_REPLIES`, `PUSHOVER_API_TOKEN`, `PUSHOVER_USER_KEY`, `POLL_INTERVAL_SECONDS`, `STATE_DIR`. Neue Namen haben Vorrang.

Der Zustand wird nicht übernommen, das ist auch nicht nötig. X markiert beim ersten Lauf alle vorhandenen Tweets als gesehen. Discord beginnt ab Start, optional mit `INITIAL_LOOKBACK_SECONDS`. Die alten Container erst stoppen, wenn postalarm läuft, sonst gibt es eine Lücke. Wenn beide parallel laufen, kommen Alarme doppelt.

## Weboberfläche

Die Weboberfläche verwaltet X-Benutzernamen, Discord-Channel-/Thread- und Benutzer-IDs sowie GBAtemp-Thread-URLs. Für jede Quelle gibt es einen eigenen Schalter für Überwachung und Pushover-Meldungen sowie einen Alarmmodus. Discord-Token, X-Cookie, Google-OAuth und Pushover-Schlüssel bleiben in den maskierten Unraid-Feldern.

1. Im Unraid-Container die Vorlage aktualisieren.
2. `WEBUI_ENABLED` auf `true` setzen und ein Passwort mit mindestens 12 Zeichen bei `WEBUI_PASSWORD` eintragen.
3. Die Portfreigabe `8080` übernehmen und danach `http://<Unraid-IP>:8080` öffnen.

Das Speichern startet den Postalarm-Prozess neu, damit neue Quellen und Intervallwerte wirksam werden. Warteschlange und Duplikatdaten bleiben erhalten. Nach dem ersten Speichern liegt die WebUI-Konfiguration in `/mnt/cache/appdata/postalarm/webui-config.json` und hat Vorrang vor den entsprechenden ID-/Namensfeldern in Unraid. Zum Zurücksetzen diese Datei löschen und Postalarm neu starten.

Die Weboberfläche verwendet HTTP Basic Auth und ist für ein privates LAN oder VPN gedacht. Den Port nicht ins Internet weiterleiten. Bei aktiver WebUI startet RSSHub auch dann mit, wenn noch kein X-Name eingetragen ist, damit X später über die Oberfläche aktiviert werden kann.

### Dashboard und Pushover-Regeln

Die Übersicht aktualisiert sich alle 15 Sekunden. Sie zeigt den Abrufstatus je Dienst, offene Meldungen und die Zahl der in 24 Stunden zugestellten Meldungen. Unter **Letzte Beiträge** erscheinen bis zu zwölf Vorschauen seit Prozessstart, auch für stummgeschaltete Ziele. Speichern startet den Prozess neu und leert diese Vorschauen.

1. Namen, IDs oder öffentliche Thread-URLs eintragen. Unter **Pushover-Regeln** erscheint für jedes Ziel eine Zeile.
2. Überwachung und Pushover für die gewünschte Plattform aktivieren. **Push** bei einzelnen Zielen abwählen, um diese stumm zu schalten. Neue Ziele sind standardmäßig eingeschaltet.
3. Optional Begriffe wie `Release, Update` eintragen. Ein Treffer als Teil des Beitragstextes genügt, unabhängig von Groß- und Kleinschreibung. Leere Felder lassen alle Texte durch. Bei Discord müssen die Regeln für Kanal und Nutzer beide passen.
4. **Einstellungen speichern**. Für zehn archivierte GBAtemp-Threads mit zwei Benachrichtigungen bleiben alle zehn URLs eingetragen und nur zwei Push-Häkchen gesetzt.

Die Regeln betreffen neue Inhaltsmeldungen. Bereits eingereihte Meldungen, Störungsmeldungen und Archivierung bleiben davon unabhängig.

## Konfiguration

| Variable | Standard | Bedeutung |
| --- | --- | --- |
| `PUSHOVER_TOKEN` / `PUSHOVER_USER` | – | Pflicht |
| `PUSHOVER_DEVICE`, `PUSHOVER_SOUND` | – | optional |
| `X_ENABLED`, `DISCORD_ENABLED` | `true` | Quelle an/aus, ohne ihre Werte zu löschen. `DISCORD_ENABLED=false` stoppt Alarme, Live-Mitschnitt und Archiv. Sind alle aus, wartet der Container im Leerlauf |
| `X_ACCOUNTS` | – | X-Namen ohne @, kommasepariert; leer = X aus, kein RSSHub |
| `TWITTER_AUTH_TOKEN` | – | `auth_token`-Cookie, nur RSSHub bekommt ihn |
| `X_MODE` | `emergency` | siehe Alarm-Modi |
| `X_POLL_INTERVAL` | `60` | Sekunden, Minimum 30 |
| `X_INCLUDE_RETWEETS`, `X_INCLUDE_REPLIES` | `false` | RSSHub-Routenparameter |
| `CACHE_EXPIRE` | `60` | RSSHub-Route-Cache in Sekunden |
| `ACCESS_KEY` | zufällig | RSSHub-Zugangsschlüssel, leer = bei jedem Start neu erzeugt |
| `SELFHEAL_AFTER`, `SELFHEAL_MAX_PER_DAY` | `3`, `3` | RSSHub-Neustart nach Twitter-API-404 in Folge, mit Tageslimit |
| `DISCORD_CHANNEL_IDS` | – | Channel-/Thread-IDs; leer = Discord aus |
| `DISCORD_USER_IDS` | – | Pflicht, wenn Discord an; geprüft wird die Autor-ID |
| `DISCORD_TOKEN` | – | nur DiscordChatExporter bekommt ihn |
| `DISCORD_GUILD_IDS` | – | optionaler zusätzlicher Serverfilter |
| `DISCORD_MODE` | `normal` | siehe Alarm-Modi |
| `DISCORD_POLL_INTERVAL` | `60` | Sekunden, Minimum 30 |
| `DISCORD_CATCHUP_HOURS` | `2` | Rückstand nach Pausen oder Ausfällen in Zeitfenstern dieser Größe nachholen, jedes Fenster ist ein eigener Export. Verhindert, dass ein großer Rückstand im Timeout hängen bleibt |
| `INITIAL_LOOKBACK_SECONDS` | `0` | nur beim allerersten Start je Kanal |
| `EXPORT_TIMEOUT_SECONDS` | `300` | je Kanalexport, 30–3600 |
| `EMERGENCY_RETRY`, `EMERGENCY_EXPIRE` | `30`, `3600` | Emergency-Modus |
| `BURST_COUNT`, `BURST_DELAY`, `BURST_PRIORITY` | `10`, `2`, `1` | Burst-Modus |
| `FAIL_ALERT_THRESHOLD`, `FAIL_ALERT_REPEAT_MIN` | `5`, `60` | Störungsmeldungen |
| `SENT_RETENTION_DAYS` | `30` | Aufbewahrung zugestellter IDs |
| `WEBUI_ENABLED` | `false` | Passwortgeschützte Weboberfläche einschalten |
| `WEBUI_PASSWORD` | – | Pflicht bei aktiver WebUI, mindestens 12 Zeichen |
| `X_NOTIFY`, `DISCORD_NOTIFY`, `GBATEMP_NOTIFY` | `true` | Pushover für neue Inhalte je Quelle an/aus; auch in der WebUI steuerbar |
| `TEST_ON_START` | `false` | Testalarm je aktiver Quelle beim Start |
| `GBATEMP_ENABLED` | `false` | GBAtemp-Überwachung ein/aus |
| `GBATEMP_THREAD_URLS` | – | öffentliche GBAtemp-Thread-URLs, kommasepariert |
| `GBATEMP_MODE` | `normal` | Pushover-Modus für neue Beiträge |
| `GBATEMP_POLL_INTERVAL` | `300` | Abfrageintervall in Sekunden, mindestens 60 |
| `GBATEMP_DOWNLOAD_ATTACHMENTS` | `true` | Neue öffentliche GBAtemp-Dateianhänge automatisch in Drive archivieren, ohne Bilder |
| `GBATEMP_ATTACHMENT_BACKFILL` | `false` | Auch bereits vorhandene Anhänge nachträglich herunterladen |
| `GBATEMP_ATTACHMENT_MAX_MB` | `100` | Größenlimit pro Datei in MiB (1–500) |
| `GOOGLE_DRIVE_CLIENT_ID` | – | OAuth-Client-ID |
| `GOOGLE_DRIVE_CLIENT_SECRET` | – | OAuth-Client-Secret |
| `GOOGLE_DRIVE_REFRESH_TOKEN` | – | OAuth-Refresh-Token; vertraulich behandeln |
| `PUID` / `PGID` | `99` / `100` | Benutzer im Container |
| `TZ`, `LOG_LEVEL` | `Europe/Berlin`, `INFO` | |

Ungültige Werte beenden den Start mit `Konfigurationsfehler: …` im Log.

IDs und Tokens: Discord-Entwicklermodus (Einstellungen → Erweitert), dann Rechtsklick → ID kopieren. Token-Anleitung siehe [Token-and-IDs.md](https://github.com/Tyrrrz/DiscordChatExporter/blob/prime/.docs/Token-and-IDs.md). X-Cookie: in einer eingeloggten x.com-Session in den Browser-DevTools unter Cookies den Wert `auth_token` kopieren.

## Discord-Abfrageintervall (adaptiv)

Discord wird im Takt `DISCORD_POLL_INTERVAL` abgefragt. Postet einer der überwachten User (`DISCORD_USER_IDS`), wechselt postalarm für `DISCORD_ACTIVE_DURATION` Sekunden auf `DISCORD_ACTIVE_INTERVAL`. Jeder weitere Treffer verlängert diese Zeit, danach geht es zurück zum normalen Takt. Der Zustand überlebt Neustarts.

Beispiel: stündlich, nach einem Treffer 2 Stunden lang alle 10 Minuten:

```
DISCORD_POLL_INTERVAL=3600
DISCORD_ACTIVE_INTERVAL=600
DISCORD_ACTIVE_DURATION=7200
```

Es geht keine Nachricht verloren, jeder Abruf holt alles seit dem letzten. Der Alarm kommt aber bis zu ein Intervall später. Der Live-Mitschnitt wird im selben Takt fortgeschrieben.

## Discord-Live-Mitschnitt

Mit `DISCORD_LIVE=true` schreibt postalarm **alle** Nachrichten aller User der überwachten Kanäle (`DISCORD_CHANNEL_IDS`) laufend als Text mit, gedacht zum Lesen durch Menschen oder einen Agenten. Grundlage ist der Export, den die Überwachung ohnehin alle `DISCORD_POLL_INTERVAL` Sekunden macht. Es entstehen also **keine zusätzlichen Discord-Anfragen**.

```
/archive/<Server>/<Kanal>/live/2026-10-27.txt
```

```
# Mein Server / #allgemein (Kanal 1356976144418865384) – 2026-10-27
# Format: [Zeit] Name (@user) #MessageID ↪ #Antwort-auf

[2026-10-27 13:37:05] Bob (@bob) #1432…118 ↪ #1432…004 (bearbeitet)
  Text der Nachricht
  [Anhang] bild.png https://cdn.discordapp.com/…
```

- Eine Datei pro Tag (Ortszeit `TZ`), chronologisch, nur angehängt.
- Kein doppelter Eintrag nach Fehlern oder Neustarts (letzte geschriebene Message-ID je Kanal).
- Schlägt das Schreiben fehl (Platte voll, Pfad weg), laufen Alarme weiter. Der Mitschnitt holt beim nächsten Abruf nach.
- Der Mitschnitt beginnt mit dem Einschalten. Ältere Nachrichten holt das Archiv (`DISCORD_ARCHIVE`).
- Bearbeitungen und Löschungen nach dem Mitschreiben werden nicht nachgetragen.

## Discord-Archiv

Optional exportiert postalarm ganze Kanäle mit allen Nachrichten aller User, unabhängig vom Alarm-Filter. Der Export läuft in einem eigenen Thread, die Überwachung läuft parallel weiter.

| Variable | Standard | Bedeutung |
| --- | --- | --- |
| `DISCORD_ARCHIVE` | `false` | Archiv an |
| `DISCORD_ARCHIVE_CHANNEL_IDS` | = `DISCORD_CHANNEL_IDS` | zu archivierende Kanäle/Threads |
| `DISCORD_ARCHIVE_FORMAT` | `HtmlDark` | `HtmlDark`, `HtmlLight`, `PlainText`, `Json`, `Csv` (DiscordChatExporter-Formate) |
| `DISCORD_ARCHIVE_INTERVAL_HOURS` | `24` | Abstand der Exporte |
| `DISCORD_ARCHIVE_MEDIA` | `false` | Anhänge, Bilder, Avatare mitladen (`--media --reuse-media`) |
| `DISCORD_ARCHIVE_SINCE` | leer | erster Export ab Datum; leer = komplette Historie |
| `DISCORD_ARCHIVE_PARTITION` | leer | große Exporte aufteilen, z. B. `5000` oder `20mb` |
| `DISCORD_ARCHIVE_TIMEOUT` | `7200` | Sekunden je Kanalexport |

Ablage im Pfad `/archive`:

```
/archive/<Server>/<Kanal>/2026-10-27_120000.html   erster Lauf: Historie bis jetzt
/archive/<Server>/<Kanal>/2026-10-28_120000.html   danach: nur Neues seit dem letzten Lauf
/archive/_media/                                    Anhänge (wenn DISCORD_ARCHIVE_MEDIA=true)
```

Jeder Lauf exportiert den Zeitraum seit dem letzten Lauf. Die Grenzen sind Discord-Message-IDs, deshalb gibt es weder Lücken noch Doppelungen. Leere Zeiträume erzeugen keine Datei. Bricht ein Export ab, wird die Teil-Datei gelöscht und beim nächsten Lauf neu versucht. Server- und Kanalnamen setzt DiscordChatExporter ein. Wird ein Kanal umbenannt, entsteht ein neuer Ordner.

Bearbeitete oder gelöschte Nachrichten werden nicht nachträglich aktualisiert. Jede Datei zeigt den Stand zum Zeitpunkt des Exports. Für das Archiv gilt dasselbe ToS-Risiko wie für die Überwachung. Ein erster Komplettexport großer Kanäle erzeugt viele API-Anfragen.

## GBAtemp-Threads in Google Drive

Mit `GBATEMP_ENABLED=true` und `GBATEMP_THREAD_URLS` überwacht postalarm öffentliche GBAtemp-Threads. Der erste Abruf lädt den gesamten Thread als TXT in den automatisch angelegten Drive-Ordner **postalarm GBAtemp** und alarmiert nicht für den Altbestand. Bei neuen oder bearbeiteten Beiträgen aktualisiert postalarm dieselbe TXT-Datei. Die Datei enthält Autor, Zeit, Beitragstext, Links und sichtbare Anhang-Metadaten. Pushover meldet neue Beiträge sowie Bearbeitungen (der erste Beitrag wird ausdrücklich gekennzeichnet); bestehende Push-Schalter, Wortfilter und Alarmmodi gelten weiter. Die Filter berücksichtigen bei Bearbeitungen alten und neuen Text sowie Anhang-Metadaten.

Die Beitrags-ID und ein SHA-256-Fingerabdruck aus Text, Links und Anhang-Metadaten dienen der Änderungserkennung. Jede beobachtete Version wird dauerhaft in `/data/postalarm.sqlite3` gespeichert; frühere Versionen werden zusätzlich als separate `-history.txt` im selben Drive-Ordner synchronisiert. Fehlgeschlagene Drive-Uploads werden auch ohne weitere neue Beiträge erneut versucht. Alarme werden unabhängig vom Drive-Upload in die persistente Warteschlange eingereiht. Identische Abrufe lösen keine neuen Alarme aus.

**Upgrade:** Beim ersten erfolgreichen Abruf nach dem Update wird der aktuelle Bestand ohne Änderungsalarme als Ausgangsstand erfasst. Alte Versionen vor diesem Zeitpunkt können nicht rekonstruiert werden. Bestehende Drive-Datei-IDs, Cursor und Einstellungen bleiben erhalten. Das bestehende `/data`-Volume nicht löschen; vor dem Upgrade die Appdata sichern.

### Automatische Datei-Anhänge in Google Drive

Neue native GBAtemp-Dateianhänge (z. B. ZIP, 7z, RAR, PDF, TXT, NRO) werden standardmäßig heruntergeladen und in `postalarm GBAtemp/Anhänge – Thread <Thread-ID>/` gespeichert. Dateinamen beginnen mit der Beitrags-ID, damit die Zuordnung zum Thread-Archiv möglich bleibt. Die Archivierung ist unabhängig von Pushover-Schaltern und Wortfiltern.

- Fotos und andere Bilddateien werden anhand von Dateinamen, MIME-Typ und bekannten Dateisignaturen übersprungen.
- Beim ersten Abruf werden vorhandene Anhänge lediglich registriert. Mit `GBATEMP_ATTACHMENT_BACKFILL=true` können sie nachträglich in die Warteschlange aufgenommen werden.
- Pro Abruf wird höchstens eine Datei aus der persistenten Warteschlange verarbeitet. Fehlgeschlagene Übertragungen werden mit Backoff erneut versucht; die Datei wird gegebenenfalls erneut vom Forum geladen.
- Downloads sind auf 100 MiB pro Datei begrenzt (konfigurierbar), werden temporär unter `/data` gespeichert und nach dem Versuch gelöscht. Zu große Dateien werden übersprungen. Nur berechtigte, öffentlich verfügbare Dateien archivieren.
- Resumable Uploads in 4-MiB-Blöcken, eine vorab reservierte Drive-Datei-ID und ein abschließender Größen-/MD5-Abgleich vermeiden unvollständige oder doppelte Uploads. Innerhalb desselben Threads werden identische Dateiinhalte zusätzlich per SHA-256 dedupliziert.
- Nur native öffentliche HTTPS-Anhang-URLs auf GBAtemp werden geladen, keine externen Download-Links, keine Anmeldung, keine Weiterleitungen zu Fremdservern, kein Entpacken oder Ausführen. Private Anhänge oder Downloads, die eine Anmeldung erfordern, können nicht archiviert werden.
- Ersetzungen unter identischer URL mit unveränderten Metadaten sowie Änderungen, die zwischen zwei Abrufen wieder rückgängig gemacht werden, sind nicht zuverlässig erkennbar. Erfasst werden neue Links bzw. sichtbare Metadatenänderungen. Gelöschte Beiträge bleiben lokal gespeichert; die aktuelle TXT zeigt den zuletzt vollständig abgerufenen Thread.

Beispiel für `GBATEMP_THREAD_URLS`:

```
https://gbatemp.net/threads/do-not-bump-spam.346302/,https://gbatemp.net/threads/another-thread.123456/
```

Die Erweiterung ruft bei jedem Durchlauf alle Seiten eines Threads ab, beginnend mit Seite 1, und wartet eine Sekunde zwischen den Seiten. Damit werden auch Änderungen an älteren Beiträgen erkannt. Das Standardintervall beträgt fünf Minuten. Eine Anmeldung wird nicht verwendet; private oder nur für eingeloggte Mitglieder sichtbare Threads funktionieren nicht.

### Einmalige Google-Drive-Freigabe

1. In der [Google Cloud Console](https://console.cloud.google.com/) ein Projekt anlegen und die **Google Drive API** aktivieren.
2. Einen OAuth-Client vom Typ **Webanwendung** anlegen. Als autorisierte Weiterleitungs-URI `https://developers.google.com/oauthplayground` eintragen.
3. Im [OAuth 2.0 Playground](https://developers.google.com/oauthplayground/) unter den Einstellungen **Use your own OAuth credentials** aktivieren und Client-ID sowie Client-Secret eintragen.
4. Den Scope `https://www.googleapis.com/auth/drive.file` autorisieren, den Code gegen Tokens tauschen und den zurückgegebenen Refresh-Token in `GOOGLE_DRIVE_REFRESH_TOKEN` übernehmen.
5. In Unraid `GBATEMP_ENABLED=true`, die Thread-URLs und alle drei OAuth-Werte eintragen. Beim ersten Lauf erstellt postalarm den Ordner **postalarm GBAtemp**.

`drive.file` beschränkt den Zugriff auf Dateien, die postalarm selbst anlegt. Die Google-Zugangsdaten gehören nur in die maskierten Unraid-Felder, nicht ins Repository oder in eine Nachricht. Bei einem OAuth-Einwilligungsbildschirm im Status **Testing** laufen Refresh-Tokens für diese Drive-Berechtigung nach sieben Tagen ab; für den Dauerbetrieb muss die OAuth-App auf **In production** gestellt werden. Google kann dabei beim eigenen Konto einen Hinweis auf die nicht verifizierte App anzeigen.

Die Drive-API nutzt Multipart-Uploads bis 5 MB pro Threaddatei. Größere TXT-Dateien (auch Verlaufsdateien) werden mit einem klaren Fehler protokolliert und beim nächsten Abruf erneut versucht; die lokale SQLite-Historie bleibt erhalten.

Damit ChatGPT die hochgeladenen Dateien später durchsuchen kann, muss Google Drive zusätzlich in ChatGPT verbunden sein. Die Verbindung von postalarm zu Google Drive und die Verbindung von ChatGPT zu Google Drive sind zwei getrennte Freigaben.

## Sicherheitsmodell

- Der Supervisor startet als root, übernimmt `/data` für `PUID:PGID` (Rechte `0700`) und startet sich per `setpriv` ohne root neu. RSSHub (Node), postalarm (Python) und DiscordChatExporter laufen danach als dieser Benutzer. Auch der Init-Prozess (`dumb-init`) läuft ohne root, damit `docker stop` trotz entfernter Capabilities funktioniert. Kein `--init` hinzufügen: Ein Init unter root ohne `CAP_KILL` kann Prozessen von uid 99 keine Signale schicken.
- Template und Compose setzen `no-new-privileges`, entfernen alle Capabilities bis auf die für den Benutzerwechsel nötigen und begrenzen Speicher und Prozesse.
- Jede Komponente bekommt nur ihre eigenen Zugangsdaten: RSSHub den X-Cookie, DiscordChatExporter den Discord-Token (per Umgebung, nie als Argument), postalarm die Pushover-Daten.
- RSSHub ist immer per `ACCESS_KEY` geschützt und wird nicht nach außen veröffentlicht. Zum Debuggen kann ein Port 1200 ergänzt werden, Aufruf dann mit `?key=…`.
- Fehlerausgaben des Exporters werden gekürzt und der Token darin geschwärzt. Nachrichteninhalte stehen nicht im Log, Tweets nur als Link.

## Zustellung

SQLite in `/data/postalarm.sqlite3` mit einer gemeinsamen Warteschlange für beide Quellen. Treffer bleiben nach Fehlern und Neustarts erhalten. Burst-Serien setzen nach einem Abbruch an der richtigen Stelle fort.

| Pushover-Antwort | Verhalten |
| --- | --- |
| 4xx, ungültiges Token oder User | Warteschlange bleibt, Zustellung pausiert |
| 4xx wegen der Nachricht | nur dieser Treffer wird verworfen (`rejected`) |
| 429 Monatslimit, 5xx, Netzwerk | Warteschlange bleibt, Wiederholung mit Backoff bis 15 min |

Genau-einmal-Zustellung ist nicht garantiert. Geht die Antwort von Pushover verloren, kann es eine Wiederholung geben, weil Pushover keinen Idempotenzschlüssel anbietet.

## Healthcheck

Jede aktive Quelle schreibt nach jedem Durchlauf `/data/heartbeat-<quelle>` mit dem spätesten erwarteten nächsten Lebenszeichen. Der Docker-`HEALTHCHECK` meldet `unhealthy`, sobald eine Frist überschritten ist. Stirbt RSSHub oder die App, beendet sich der Container, und die Restart-Policy greift.

## Entwicklung

Python 3.11+, keine Pakete:

```sh
python3 -m unittest discover -s tests -v
docker build -t postalarm:local .
docker run --rm -e HOME=/tmp -v "$(mktemp -d):/data" --entrypoint python3 postalarm:local /opt/postalarm/postalarm.py --self-test
```

Die CI testet Python, baut ein amd64-Testimage und prüft darin: Tests mit dem Python im Image, Selbsttest von DiscordChatExporter als uid 99 mit entfernten Capabilities, Start von RSSHub und App ohne root, Trennung der Zugangsdaten, den RSSHub-Schlüssel und sauberes `docker stop`. Erst danach werden die amd64/arm64-Images veröffentlicht. Das Image wird wöchentlich neu gebaut, um RSSHub-Updates zu ziehen.

DiscordChatExporter `2.48` wird als offizielles Release-Asset geladen und per SHA-256 geprüft. Für ein Update `DCE_VERSION` und die beiden Prüfsummen im Dockerfile anpassen.

### RSSHub-Workaround `x-client-transaction-id`

Seit dem RSSHub-Image vom 2026-11-06 ([#23808](https://github.com/DIYgod/RSSHub/pull/23808), Upgrade auf `x-client-transaction-id` 0.3.3) scheitern X-Abrufe mit `HTTP 503: ClientTransaction has not been initialized`. RSSHub ([client-transaction-id.ts](https://github.com/DIYgod/RSSHub/blob/master/lib/routes/twitter/api/web-api/client-transaction-id.ts)) setzt nur `isInitialized: true`, Version 0.3.3 prüft aber `this.keys` und gibt `key`/`animationKey` nicht mehr als Felder zurück. Der Dockerfile setzt deshalb beim Build Version 0.3.2 ein (per SHA-256 geprüft), aber nur solange RSSHub 0.3.3 mit dem alten Code ausliefert. Das Build-Log zeigt, ob der Schritt gegriffen hat. Behebt RSSHub das selbst, kann der Schritt entfernt werden.

## Lizenz

MIT, siehe LICENSE. RSSHub und DiscordChatExporter sind eigenständige Projekte unter ihren eigenen Lizenzen.
