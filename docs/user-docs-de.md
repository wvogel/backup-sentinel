# Backup Sentinel -- Benutzerhandbuch

![Übersicht](screenshot-overview-de.png)

## Inhaltsverzeichnis

1. [Dashboard](#dashboard)
2. [Cluster-Detailseite](#cluster-detailseite)
3. [Berichte](#berichte)
4. [Benachrichtigungen](#benachrichtigungen)
5. [Einstellungen](#einstellungen)
6. [Design & Sprache](#design--sprache)

---

## Dashboard

Das Dashboard (`/`) bietet eine Gesamt-Übersicht über alle überwachten Proxmox-Cluster.

### Restore-Tests

Oben steht ein Kasten *Restore-Tests* (der ganze Kasten führt zu `/restore`). Rechts sechs Kacheln, so breit wie die der Cluster-Zeilen:

- **Queue** -- Restore-Tests, die in der Warteschlange stehen.
- **Abdeckung** -- Anteil der testpflichtigen VMs mit gültigem Restore-Test (auch wenn er bald abläuft), ganze Prozent, abgeschnitten. Grün (>= 80 %), Gelb (>= 50 %), Rot (< 50 %).
- **Getestet** -- VMs mit Restore-Test von denen, die einen brauchen (z. B. „12/83“).
- **Fällig** -- VMs, deren Restore-Test-Intervall abgelaufen ist oder bald abläuft.
- **Kritisch** -- VMs, deren Restore-Test deutlich überfällig ist.
- **Diesen Monat** -- Im laufenden Kalendermonat dokumentierte Restore-Tests.

Darunter links der laufende Restore mit demselben Ring und denselben Details wie auf `/restore` (VM, Phase, gelesene Daten, Durchsatz, voraussichtliches Ende, Disk-Leiste mit Fortschritt), live aktualisiert; beim Hochfahren und Prüfen der Erreichbarkeit zählt ein Countdown mit Balken das Prüffenster herunter (erste Wartezeit plus Timeout), bis der Test aufgibt; läuft nichts, der Zustand der Queue. Rechts die Ringe für RAM und Storages des Restore-Servers.

Ganz unten listet *Wiederherstellungs-Nachweise* die letzten Restore-Tests als Tabelle: VM, Start, Ende, Dauer, Status und die Checks des automatischen Tests (ICMP, ARP, jeder TCP-Port; grün = auf mindestens einer IP des Gasts bestanden). Manuell dokumentierte Tests zeigen ihr Datum und „manuell dokumentiert“. Der Tooltip der Dauer zeigt, wo die Zeit blieb (Vorbereitung, Backup prüfen, Helfer-Container, Wiederherstellen mit Durchsatz, Netzwerk anpassen, Hochfahren, Erreichbarkeit prüfen). *Hochfahren* läuft vom Start-Befehl bis zum ersten grünen Check (ICMP, ARP oder ein Port), danach zählt *Erreichbarkeit prüfen*. Wird kein Check grün, steht bei Hochfahren „–“ – wie schnell der Gast hochfuhr, ist dann unbekannt, nicht dass er nicht hochfuhr; die ganze Zeit ab dem Start zählt dann zu *Erreichbarkeit prüfen*. Die Aufteilung gibt es auch für Läufe, die nach einem Update der Anwendung fortgesetzt wurden: Jeder Phasenwechsel wird mit Zeitpunkt gespeichert, die Zeit während des Neustarts zählt zur laufenden Phase.

### Cluster-Zeilen

Darunter folgt je Cluster eine Zeile, alle gleich hoch:

- **Name** des Clusters, darunter die **Sync-Symbole**: ein Server-Symbol für PVE und ein Datenbank-Symbol je PBS. Ihre Farbe zeigt, wie aktuell die Daten sind: grün = letzter Sync erfolgreich und höchstens zwei Sync-Intervalle her (ein ausgelassener Lauf ist in Ordnung), gelb = länger her oder der letzte Versuch schlug fehl, rot = seit über 24 Stunden kein erfolgreicher Sync bzw. letzter PBS-Sync fehlgeschlagen, grau = PBS noch nie synchronisiert. Ein gemeinsamer Tooltip nennt für PVE den Zustand, den letzten erfolgreichen Sync und ggf. „Fehlerzustand seit“, für jeden PBS den letzten Sync und sein Ergebnis.
- Neben dem Namen, was **gerade läuft**: „1 Backup“, „2 Backups“, „1 Replikation“ mit drehendem Symbol (Tooltip: die VMs bzw. Quelle → Ziel). Ist wenig Platz, rutschen sie neben die Symbole; die Zeile wird dadurch nicht höher.
- Rechts die **Kacheln**: Nodes, VMs, kritisch, Warnungen, verschlüsselt, Restore fällig. „Restore fällig“ zählt VMs, deren Restore-Test überfällig ist oder noch nie stattfand – nicht die Vorwarnung „fällig in N T“. Kacheln mit Handlungsbedarf sind farbig umrandet. Hat der Cluster ein Quorum-Device (QDevice), steht in der Nodes-Kachel ein kleines „+Q“ neben der Zahl (Tooltip: Zustand und QNetd-Host); ist es nicht verbunden, wird die Kachel gelb.

Klicken Sie auf eine Cluster-Zeile, um zur Detailseite zu navigieren.

---

## Cluster-Detailseite

Die Cluster-Detailseite (`/clusters/<slug>`) bietet einen detaillierten Einblick in einen einzelnen Proxmox-Cluster.

![Cluster-Detailseite](screenshot-cluster-de.png)

### Sync-Status

Im oberen Bereich zeigt die Hero-Sektion:

- **Sync-Button** -- Löst eine sofortige Neusynchronisation des Clusters aus.
- **Sync-Status** -- Im Schaubild (siehe *Backup-Ziele und Replikation*) ist das Server-Symbol des Clusters (PVE) und das Datenbank-Symbol jedes PBS farbig wie auf der Übersicht; der Tooltip nennt Zustand und letzten Sync. Ohne Schaubild stehen die Symbole in der Kopfzeile.
- **Sync-Log** -- Ein Klick auf ein Sync-Symbol öffnet das Log in einem Fenster über der Seite, ans Ende gescrollt. Das Kopier-Symbol oben rechts kopiert das ganze Log (ein Haken bestätigt es); ×, Esc oder ein Klick daneben schließen es. Läuft gerade ein Sync, erscheint dort das Live-Log. Dasselbe Fenster zeigt auch die Notiz eines Restore-Tests.

### Geplante Jobs

Solange der Cluster nicht aktiv geschaltet ist, listet im Reiter *Jobs* die Box *Geplante Jobs* alle geplanten Jobs: die PVE-Backup-Jobs des Clusters (mit der Zahl der erfassten Gäste) und je PBS im Schaubild dessen Sync-, Prune-, Verify- und Garbage-Collection-Jobs (GC). Ein abgeschalteter Job ist als *deaktiviert* markiert; ein leerer Zeitplan zeigt einen Strich. Ist der Cluster aktiv, sind seine früheren Jobs abgeschaltet und werden nicht mehr gelistet; im Reiter *Betrieb* steht dann der Kasten *Notfall-Jobs* mit den Jobs, die Sentinel selbst anlegt und laufend weiterschiebt (sie greifen nur, wenn Sentinel ausfällt): die Notfall-Backup-Jobs in PVE, die Notfall-Prune-Jobs und die Notfall-Sync-Jobs der Offsite-Routen des Clusters.

*Kollisionen der letzten 7 Tage* nennt, wo sich Jobs wirklich überschnitten haben, neueste zuerst (die ersten 20, der Rest hinter *Alle anzeigen*): GC und Verify gleichzeitig, ein Prune während eines GC, mehr Nodes gleichzeitig auf einem Datastore als er vertragen soll, oder ein Node, der in zwei Durchgängen auf verschiedene Ziele lief. Die Zeiten sind Ortszeit.

### Reiter

Unter der Überschrift und den Kennzahlen hat die Seite bis zu sieben Reiter (im aktiven Betrieb fünf), gebaut wie die Reiter der Einstellungen:

- *Übersicht*: das Schaubild *Backup-Ziele und Replikation*, der Hinweis auf unverschlüsselte Gäste und die Gäste-Tabelle.
- *Ablauf*: was gerade geschieht – eine schmale Zeile mit den Schaltern (*Pause …*, *Stopp …*: links für alle Cluster, rechts – im aktiven Betrieb – nur für diesen) und der Kasten *Verlauf* bzw. *Dry-Run* mit Zeitleiste und Entscheidungen. Wer die Einstellungen nicht ändern darf, sieht hier den Modus als eine Zeile.
- *Wartung* (nur Admins): die Wartungsfenster des Clusters; läuft eine Wartung, steht oben die Wartungszeile mit *Verlängern um* und *Wartung beenden*, und am Reiter ein Schraubenschlüssel.
- *Einstellungen* (nur Admins): der Kasten *Ablauf* mit Modus, Zeiten, stündlichem Fenster und Standards, darin *Aufbewahrung*, der Vorschlag aus den Jobs und die Konflikte.
- *Bereitschaft* (nicht im aktiven Betrieb): die Checkliste *Bereitschaft* (Admins), *PVE prunt selbst* (Admins und Operatoren; Viewer sehen eine Zeile wie auf der Startseite) und *In PVE nicht mehr vorhanden*.
- *Jobs* (nicht im aktiven Betrieb): *Geplante Jobs* mit den *Kollisionen der letzten 7 Tage*.
- *Betrieb* (ganz hinten): der Kasten *Aktiver Betrieb* mit *Aktiv schalten …* bzw. *Zurückgeben …*. Im aktiven Betrieb stehen hier auch, was sonst eigene Reiter hat: *Notfall-Jobs*, *PVE prunt selbst*, *In PVE nicht mehr vorhanden* und zuletzt die Checkliste *Bereitschaft*. Ein „!“ am Reiter heißt: Der Kasten *Aktiver Betrieb* hat offene Punkte, PVE prunt selbst, oder (Admins) eine Prüfung der Bereitschaft ist nicht erfüllt. Nach einer Rückgabe sind *Bereitschaft* und *Jobs* wieder eigene Reiter. **Kein Zurück …** (Admins, mit Rückfrage) legt fest, dass Sentinel den Cluster dauerhaft dirigiert: *Zurückgeben …*, der Kasten *Aktiver Betrieb* und die Checkliste *Bereitschaft* entfallen, der Reiter heißt dann *Notfall-Jobs* (offene Punkte des aktiven Betriebs stehen dann im Reiter *Ablauf*), und das „!“ am Reiter kommt nur noch, wenn ein Notfall-Job fehlt oder nicht mehr vorgeschoben wird, PVE selbst prunt oder der aktive Betrieb offene Punkte hat. Ein Hinweis der Checkliste (Zeile mit „i“ oder ohne Abhilfe) setzt das „!“ nie.

Ein Reiter, in dem für diesen Cluster und die eigene Rolle nichts steht, wird nicht gezeigt. Der Reiter steht in der Adresse (`#overview`, `#run`, `#run-maintenance`, `#run-settings`, `#run-readiness`, `#run-jobs`, `#run-ops`): ein Link oder ein Neuladen öffnet denselben Reiter, und nach dem Speichern eines Formulars geht es zurück in den Reiter, aus dem man kam. Ein Link auf einen Kasten (`#dryrun`, `#readiness`, `#pve-prune`, `#gone-guests`) öffnet dessen Reiter und rollt zum Kasten. Ein kleiner Punkt am Reiter *Einstellungen* heißt: hier gibt es etwas zu tun – der Vorschlag aus den Jobs hat offene Gäste oder Konflikte (Admins). Ein „!“ am Reiter *Bereitschaft* heißt: PVE prunt selbst. Restore-Tests haben hier keinen Reiter; sie werden im Restore-Bereich (`/restore`) dokumentiert und aufgelistet.

### Ablauf (Einstellungen für den Backup-Conductor)

Der *Conductor* soll Backups, Sync, Prune, GC und Verify selbst anstoßen, statt geplante Jobs laufen zu lassen. Heute tut er das für **Prune, GC und Verify eines Datastores, den ein Admin auf *aktiv* geschaltet hat** (siehe *Aktiver Betrieb* unten), für die **Backups eines Clusters**, der auf *aktiv* steht, und für die **Pulls einer Offsite-Route**, die auf *aktiv* steht; bei allem anderen legen Admins nur fest, was sie wollen. Die Einstellungen sitzen dort, wo man die Dinge sieht:

- **Box *Ablauf*** (nur Admins, im Reiter *Einstellungen*): Modus (*aus* oder *Dry-Run*), tägliche Startzeit (Standard 18:30), Nachtende (7:00), Wochentag der wöchentlichen Gäste (Freitag), Standard-Ziel, Standard-Offsite und Standard-Fleecing. Alle drei Standards sind Auswahlen aus dem, was es gibt: das Ziel aus den PBS-Storages des Clusters, das Offsite aus den für den Cluster bekannten Routen (als `Quelle → Ziel`; die Routen werden bei jedem Sync aus den Pull-Sync-Jobs abgeleitet, es gibt sie also, ohne dass man etwas übernimmt), das Fleecing aus *aus* und den Storages, die Gast-Images aufnehmen (kein PBS, nicht deaktiviert). Konnte keine Route abgeleitet werden, zeigt die Auswahl *keins* und sagt, dass kein Pull-Sync-Job von einem Datastore dieses Clusters zu einem registrierten PBS gefunden wurde. *Fleecing je Node* unter den Feldern ist zugeklappt, solange kein Node abweicht; mit einer Auswahl je Node (*Standard (= …)*, *aus* oder ein Storage, den der Node nutzen kann) legt man fest, wo ein Node abweichen soll. Solange für den Cluster noch keine eigenen Einstellungen gespeichert sind, zeigen die Auswahlen, was die vorhandenen Jobs ergeben (Ziel, Offsite und Fleecing, das die meisten Gäste und Jobs nutzen), mit dem Hinweis *vorbelegt aus den vorhandenen Jobs – noch nicht gespeichert*; geschrieben wird erst beim Speichern. *Aus Jobs übernehmen* liest die vorhandenen PVE-Backup-Jobs und PBS-Prune- und Sync-Jobs und trägt daraus die Standards ein, die noch nicht gesetzt sind (Ziel, Offsite, Fleecing und das Fleecing eines Nodes, dessen Jobs abweichen), außerdem Ziel, Takt und Offsite der Gäste, die Offsite-Routen und die Aufbewahrung der Namespaces, aber nur für Gäste ohne Konflikt und ohne eigene Einstellungen. Gäste, deren Jobs auf mehrere Ziele schreiben, bleiben unberührt; sie stehen als *Konflikte* in der Box, und *entscheiden* öffnet den Dialog dieses Gasts im Reiter *Übersicht*.
- **Gäste-Tabelle:** Die Spalte *Backup → Offsite* zeigt das, was für den Gast gilt: Ziel (Storage), *wöchentlich* nur bei wöchentlichem Takt, dann `→ PBS/Datastore[/Namespace]` des Offsite-Ziels (der PBS mit dem Namen, den das Schaubild zeigt; ohne Namen der Host), oder *kein Backup*. Grau heißt: der Gast folgt nur dem Standard. Ein Warnzeichen steht bei einem Konflikt oder wenn das Ziel fehlt oder kein Backup-Storage des Clusters ist. Für Admins **ist die Zelle ein Knopf**: ein Klick (oder Enter/Leertaste auf der fokussierten Zelle) klappt die Zeile des Gasts auf, rollt zum Kasten *Backup-Einstellungen* und setzt den Fokus auf das erste Feld. Der Kasten steht auch beim normalen Aufklappen der Zeile vor der *Backup-Historie* und zeigt die gespeicherten Werte des Gasts (andere Rollen sehen sie als eine Zeile, ohne Felder): Ziel (*Standard (= Name)*, *kein Backup* oder ein PBS-Storage), Offsite (*Standard (= Route)*, *keins* oder eine Route), Takt (*täglich*, *wöchentlich*; *automatisch (erkannt: täglich|wöchentlich)* folgt dem, was Sentinel aus den Backup-Jobs erkennt, und ist gewählt, solange keine feste Erwartung gesetzt ist; Speichern legt dann nichts fest, und nur eine Änderung des Takts oder von *kein Backup* ändert die erwartete Backup-Art. Gäste, die in v3.34/v3.35 oder im alten Feld auf wöchentlich oder *kein Backup* standen, behalten das), Fleecing (*Standard*, *aus* oder ein Storage) und die eigene Aufbewahrung (alle Felder leer: es gilt die Aufbewahrung des Namespace für den Takt dieses Gasts, sie steht grau da; sobald ein Feld gefüllt ist, gilt nur das Eingetragene, es steht nichts mehr grau da und leere Felder behalten nichts). Admins haben außerdem links ein Häkchen je Zeile (und im Kopf für alle sichtbaren); mit Auswahl erscheint unter der Tabelle eine Leiste: *Ziel setzen…*, *Offsite setzen…*, *Takt setzen…*, *Kein Backup* und *Mehr…* (Fleecing, standardmäßig unverändert, und eigene Aufbewahrung). Die Leiste gilt für genau die ausgewählten Gäste und sendet nur, was man gewählt hat. Ein Hinweis über der Tabelle sagt das, solange der Conductor in Benutzung ist. Andere sehen die Spalte (nur lesend, ohne Häkchen) nur, wenn der Modus nicht *aus* ist. Der Takt und *kein Backup* gelten zugleich für die Überwachung (erwartete Backup-Art, Warnungen, die Markierung *w*) und für den Conductor; das frühere Feld *Backup-Frequenz* gibt es nicht mehr, frühere Entscheidungen wurden übernommen. Der Dialog der Leiste bleibt für mehrere Gäste. Die Spalte steht nur dann in voller Form da, wenn die ganze Tabelle ohne jeden Umbruch in eine Zeile passt (die Form hat höchstens zwei Zeilen und bricht in keiner um). Sonst schrumpft sie zuerst auf ein Symbol (der Tooltip nennt den ganzen Plan, das Warnzeichen bleibt, ein Klick zeigt die Einstellungen weiter); danach wird die Tabelle dichter (dünnere Balken, weniger Abstand zwischen den Zellen), dann steht das Datum des letzten Backups in zwei Zeilen, und erst dann brechen Spalten um (alle Zeilen sind dann gleich hoch; Namen von VM und Node brechen nie an einem Bindestrich, nur die Markierungen wie *w* und *HA* rutschen als Gruppe in eine zweite Zeile), danach verschwindet die Spalte, und der Verlauf wird zuletzt gekürzt. Reicht auch das nicht, scrollt die Tabelle waagerecht. Routen heißen überall gleich: `PBS/Datastore[/Namespace] → PBS/Datastore[/Namespace]`.
- **Offsite-Sync läuft:** Wird der Snapshot eines Gasts gerade offsite kopiert (Sync-Job des ziehenden PBS), zeigt die Zeile in der Spalte *Backup → Offsite* in Blau den Pfeil mit fließendem Strich und den Text *Offsite-Sync läuft* (in der Symbolform nur den Pfeil; Tooltip und Screenreader nennen Snapshot, Volume *k von n* und den Fortschritt des Jobs in %). Das ist etwas anderes als ein laufendes Backup (türkis, Füllung der Zeile) und kann gleichzeitig erscheinen. In der aufgeklappten Zeile zeigt der Kasten *Volumes* je Volume *offsite ✓* (kopiert, Tooltip mit Größe und Rate), *offsite läuft* oder *offsite ausstehend*, darüber eine Zeile mit Start, Snapshot und Ziel. Quelle ist nur das Task-Log des Sync-Jobs (nur lesend, höchstens alle 20 s je Job); innerhalb eines Volumes gibt es keinen Prozentwert. Volumes, die vom Backup ausgenommen sind (`backup=0`), stehen nicht als ausstehend da. Sichert ein anderer Cluster dieselbe Gruppe in denselben Namespace, steht die Markierung bei beiden, und die Volumes zeigen nur, was das Log sagt. Die Anzeige aktualisiert sich mit der Abfrage der laufenden Backups, ohne Neuladen; alle Rollen sehen sie.
- **Datastore im Schaubild:** Admins sehen neben dem Namen eines Datastores auf einem registrierten PBS ein kleines Zahnrad. Das Fenster stellt ein: *Langsamer Datastore (nur 1 schwerer Vorgang gleichzeitig)* (Ausnahme seit v4.16.0: ein Verify und genau ein Pull laufen dort nebeneinander, damit ein tagelanger Verify die Offsite-Pulls nicht aufhält), GC-Intervall (1 bis 30 Tage), *Neue Snapshots prüfen alle … Tage* (1 bis 90, Standard 5), Verify-Wiederholung (1 bis 365 Tage), den Modus und je Namespace, in den Backups oder ein Pull-Sync schreiben, die Aufbewahrung (täglich und wöchentlich; leere Felder gelten als Standard). Darunter stehen die Offsite-Routen an diesem Datastore mit ihren Zeitfenstern (Wochentag und Uhrzeit von/bis, beliebig viele), dem Beginn des Wochenzyklus (Standard Freitag 18:00) und einem Limit wie `50MiB`. Sentinel prüft die neuen Snapshots einer Gruppe nicht nach jedem Backup, sondern alle fünf Tage in einem Verify (das liest viel weniger, als fünfmal zu prüfen), und plant jeden Tag neu: Solange ein Cluster, der auf den Datastore sichert, in seinem Nachtfenster ist und dort noch fällige Gäste hat, startet kein neuer Verify; sind die Backups der Nacht durch, startet zuerst der längste fällige Verify, danach nur noch, was voraussichtlich vor der nächsten Nacht fertig wird. Ein Verify wird nie für ein Backup abgebrochen: Braucht er länger, läuft er neben den Backups weiter, auch über zwei Tage; auf einem langsamen Datastore schreibt währenddessen ein Backup zugleich statt zwei. Offsite-Kopien können dadurch bis zu fünf Tage älter sein als das neueste Backup (kopiert wird nur Verifiziertes). Es zählen nur Gäste, die jetzt starten könnten (Node online, nicht in Wartung, keine Pause vor dem zweiten Versuch).
- **Vererbte Standards (App → PBS → Datastore/Namespace → Gast).** Was ein Feld leer lässt, erbt es von der Ebene darüber, und das Feld zeigt den geerbten Wert grau; der Tooltip (Mauszeiger auf das Feld) sagt, woher er kommt: *vom PBS <Name>*, *App-Standard (Einstellungen → Ablauf)* oder *eingebauter Standard*. Ein gespeicherter Wert, der dem geerbten gleicht, bleibt ein gespeicherter Wert (er wird normal, nicht grau gezeigt). Die Kette gilt für die Aufbewahrung (Gast → Namespace → PBS → App → eingebaut; die Aufbewahrung eines Gasts oder Namespaces ersetzt die geerbte ganz), für GC-Intervall und Verify-Wiederholung (Datastore → PBS → App → eingebaut), für Startzeit, Nachtende und Wochentag eines Clusters, für die Zeitfenster und den Wochenzyklus einer Route und für die Pulls je Richtung eines PBS (jeweils → App → eingebaut). Die eingebauten Werte: täglich *keep-daily 30 + keep-monthly 6*, wöchentlich *keep-weekly 5 + keep-monthly 6*, Offsite-Kopien *keep-last 4*, GC alle 7 Tage, Verify nach 30 Tagen, Start 18:30, Nachtende 7:00, Freitag, die Standard-Zeitfenster (Freitagabend bis Montagmorgen, Montag bis Donnerstag je 18:30 bis 7:00), Wochenzyklus ab Freitag 18:00, ein Pull je Richtung.
- **Einstellungen → Reiter *Ablauf*** (nur Admins): die App-Standards in vier Kästen, jeder für sich speicherbar und mit *auf eingebauten Standard zurücksetzen*: *Aufbewahrung* (Tägliche VMs, Wöchentliche VMs, Offsite-Kopien; eine leere Zeile heißt: eingebauter Standard), *Wartung* (GC-Intervall, Neue Snapshots prüfen alle … Tage, Verify-Wiederholung), *Tagesablauf* (tägliche Startzeit, Nachtende, Wochentag der wöchentlichen Gäste) und *Sync* (Zeitfenster, Wochenzyklus, Pulls je Richtung). Die Felder sind mit den heutigen Werten vorbelegt; ein Wert, der dem eingebauten gleicht und nicht schon gespeichert war, wird nicht gespeichert (er gilt weiter als eingebauter Standard). Jede Änderung steht im Änderungsprotokoll.
- **Zahnrad am PBS** (Admins, nur an registrierten PBS-Kästen im Schaubild): das Fenster *Ablauf – <PBS-Name>* stellt für alle Datastores dieses PBS ein, was sie nicht selbst festlegen: gleichzeitige Pulls je PBS (hinein und heraus) und je Strecke (ein Quell-PBS in diesen PBS; so teilen sich mehrere Quellen die Plätze des Ziels), GC-Intervall, Neue Snapshots prüfen alle … Tage, Verify-Wiederholung und die Aufbewahrung für Tägliche VMs, Wöchentliche VMs und Offsite-Kopien. Leere Felder erben den App-Standard (grau).
- **Aufbewahrung im Reiter *Einstellungen* des Clusters** (Admins): unter den Standards der Cluster-Box steht der Kasten *Aufbewahrung* mit einem Raster je Namespace, in den die Gäste dieses Clusters sichern (Zeilen *Tägliche VMs* und *Wöchentliche VMs*, Kopfzeile einmal, Beschriftung *PBS | Datastore[ | Namespace]*), und je Namespace, in den eine Offsite-Route des Clusters kopiert (eine Zeile *Offsite-Kopien*, Beschriftung *Offsite: PBS | Datastore[ | Namespace]*). Es sind dieselben Zeilen und dasselbe Raster wie im Fenster des Datastores; Speichern kehrt in den Reiter zurück. Ein Namespace, in den ein Sync schreibt, hat die Aufbewahrung der Offsite-Kopien für alle Gäste dort (sie wird in beiden Spalten des Namespaces gespeichert).

Routen und Datastores gehören keinem Cluster: ändert man sie von einem Cluster aus, gilt es in jedem Cluster, dessen Schaubild sie zeigt.

### Dry-Run (was der Conductor tun würde)

Stell *Modus* im Kasten *Ablauf* (für den Cluster) oder im Fenster eines Datastores (das Zahnrad im Diagramm) auf *Dry-Run*. Ab dann plant Sentinel jede Minute so, als hätte es das Sagen, und schreibt auf, was es starten **würde**. **Nichts wird gestartet, gestoppt oder verändert**: Deine geplanten Jobs laufen wie bisher, der Dry-Run schaut nur, was gerade los ist (er liest, er schreibt nie). Der Kasten *Dry-Run* im Reiter *Ablauf*, unter der Statuszeile und dem Kasten *Aktiver Betrieb*, zeigt es allen, die den Cluster sehen dürfen. Ein Cluster im Dry-Run hat außerdem auf der Startseite in seiner Karte eine blasse Zeile (*Dry-Run: Sentinel würde jetzt 2 Backups und 1 Sync laufen lassen.*); die Karte öffnet die Cluster-Seite, der Dry-Run steht dort im Reiter *Ablauf*; der Bereich *Backup* in der Navigation trägt einen kleinen Ring, solange ein Dry-Run an ist.

- **Die Überschrift** sagt, was Sentinel gerade laufen lassen würde (*Sentinel würde jetzt 2 Backups und 1 Sync laufen lassen.* oder *Im Moment würde Sentinel nichts starten.*) und seit wann der Dry-Run aufzeichnet.
- **Die Zeitleiste** zeigt die letzten 24 Stunden und die nächsten 12 Stunden, die Zeit läuft von links nach rechts, alle 3 Stunden steht ein Strich in Ortszeit, um Mitternacht das Datum, und eine rote Linie markiert *jetzt*. Es gibt eine Bahn je Node des Clusters und eine je Datastore seines Diagramms (benannt *PBS | Datastore*, ein langsamer Datastore ist markiert). Jede Bahn hat zwei Zeilen: *Jobs heute* in gefüllten Balken zeigt, was deine geplanten Jobs wirklich getan haben (Backup, Sync, Verify, Garbage Collection, Prune als dünner Strich), *Sentinel* in schraffierten Balken zeigt, was Sentinel in dem Moment gestartet hätte, in der Farbe der Art. Ein Balken, der mit einem roten Schnitt endet, ist eine Aufgabe, die Sentinel abgebrochen hätte. Ein rot gefüllter Balken ist eine fehlgeschlagene Aufgabe. Ein Backup von Sentinel steht auf dem Node und auf dem Datastore, ein Sync auf seinem Ziel und, wenn das Diagramm sie zeigt, seiner Quelle. Fahr über einen Balken oder spring mit der Tab-Taste hin für den Tooltip: Gast, was, von wann bis wann und wie lange (bei Balken von Sentinel *geschätzt*, weil es keinen Lauf gibt) und **warum** Sentinel es starten würde, als Satz.
- **Farben und Zeichen der Zeitleiste:** Jede Art hat ihre eigene Farbe (Backup blau, Sync orange, Verify türkis, Garbage Collection gelb, Prune als Strich); Rot heißt immer *fehlgeschlagen*. Seit v4 führt Sentinel die Aufgaben aus: Was Sentinel selbst gestartet hat, ist ein normaler gefüllter Balken ohne Zeichen. Markiert wird nur die Ausnahme: Eine Aufgabe, die **nicht** Sentinel gestartet hat, obwohl Sentinel diese Art dort ausführt (Prune, GC und Verify auf einem aktiven Datastore, Backups von Gästen eines aktiven Clusters, Syncs in einen Datastore, dessen Routen alle aktiv sind), ist nur gestrichelt in der Farbe der Art umrandet, ihr Tooltip beginnt mit *Nicht von Sentinel gestartet*, und in der Liste der Läufe steht *fremd* daneben. Was gerade läuft, trägt eine Schraffur, die sich bewegt (steht still, wenn das System reduzierte Bewegung verlangt). Ein Lauf eines anderen Clusters auf einem gemeinsam genutzten Datastore (sein Gast gehört einem anderen Cluster, oder der Pull kommt aus einem Datastore außerhalb dieses Diagramms) ist nur durchgezogen umrandet, ohne Füllung. Auf Bahnen, die Sentinel nicht ausführt (Dry-Run oder aus), bleiben die Balken der geplanten Jobs gefüllt (Legende *gefüllt: geplante Jobs*, nur wenn es solche Bahnen gibt). Ein blasser Balken ist eine eigene Aufgabe, die abgebrochen wurde oder deren Ausgang unbekannt ist; *×n* an einem Strich fasst n gleiche Läufe innerhalb einer Stunde zusammen. Am Namen einer Bahn steht ein Chip nur für die Ausnahme: *Dry-Run* (der Datastore ist im Dry-Run, in einem Kasten, der auch Aktives zeigt), *Dry-Run aus*, *langsam*.
- **Ausschnitt und Zoom:** Über der Zeitleiste wählt *6 h*, *24 h* oder *alles* (die ganzen 36 Stunden) den sichtbaren Ausschnitt, *−* und *+* zoomen stufenweise; *6 h*, *24 h* und das erste Vergrößern rücken *jetzt* in die Mitte. Strg (⌘) + Mausrad oder das Zusammenziehen auf dem Trackpad zoomt um die Stelle unter dem Mauszeiger, das Mausrad allein scrollt wie gewohnt die Seite. Mit gedrückter Maustaste lässt sich die Zeitleiste seitlich verschieben, auf dem Touchscreen mit dem Finger (Zoomen mit zwei Fingern gibt es dort nicht). Namen und Zeilenbeschriftung bleiben beim Verschieben stehen. Zoomstufe und Ausschnitt bleiben beim minütlichen Nachladen und beim Wechsel der Reiter erhalten, die Zoomstufe merkt sich der Browser.
- **Die Tabelle** unter der Zeitleiste nennt, das Neueste zuerst, in einer Liste, was Sentinel entschieden hat, und die echten Aufgaben, für die keine Entscheidung steht (geplante Jobs, von Hand Gestartetes): vorn der Status als Symbol, dann *Zeit* (von – bis, sobald die Aufgabe zu Ende ist), *Aktion* (die Art als Symbol in ihrer Farbe, der Gast) und *Ort*. Worte stehen nur am Ende der Zeile, wo sie etwas sagen (warum nicht gestartet, warum fehlgeschlagen), der Rest steht im Hover. Ein Abbruch hat keine eigene Zeile: die abgebrochene Aufgabe trägt das Abbruch-Symbol, ihr Hover sagt *Abbruch gesendet* und warum (zum Beispiel *Ende des Sync-Fensters*). 20 Zeilen je Seite, *Zurück* und *Weiter* blättern (höchstens 100 Zeilen; Zeilen, die einen Blick brauchen, fallen nie heraus).
- **Hinweise** über der Zeitleiste sagen, was fehlt: dass noch keine Entscheidung gefallen ist (die erste Runde läuft innerhalb einer Minute nach dem Einschalten), dass ein PBS nicht gelesen werden kann (seine Datastores werden dann nicht geplant: *kein Recht, seine Aufgabenliste zu lesen* heißt, dass dem Token das Recht *Sys.Audit* fehlt, siehe Administrationshandbuch), dass die laufenden Backups eines Nodes oder des Clusters nicht lesbar sind, dass der Verify-Status eines Datastores noch nicht eingelesen ist (nach dem nächsten Sync), dass nur Datastores geplant werden, weil der Cluster selbst aus ist, oder dass Prune, GC und Verify auf den Datastores im Dry-Run nur geplant werden (bei einem aktiven Cluster). Dass Sentinel etwas ausführt, ist der Normalfall und steht nicht eigens da.

Der Dry-Run vergleicht sich laufend mit der Wirklichkeit: Was er gestartet hätte, gilt für seine eigene nächste Entscheidung als erledigt (er entscheidet also nicht jede Minute dasselbe Backup), bis die echten Daten dasselbe oder etwas anderes zeigen. Er zeigt damit gut, *wann* Sentinel handeln würde, ist aber kein Versprechen für das genaue Ergebnis später.

### Bereitschaft (was für den Dry-Run und den aktiven Betrieb fehlt)

Admins sehen im Reiter *Bereitschaft* ganz oben den Kasten *Bereitschaft* (im aktiven Betrieb: unten im Reiter *Betrieb*). Er schaut (nur lesend) bei PVE und PBS nach, was bereit ist und was fehlt, und zeigt es als Liste. Jede Zeile hat eine Marke mit einem Wort (*Bereit*, *Fehlt*, *Unbekannt*), einen Titel, was gefunden wurde und bei *Fehlt*, was zu tun ist. Oben steht eine Zeile wie *Dry-Run: 5 von 6 bereit · Aktiver Betrieb: 2 von 6 bereit*.

- **Für den Dry-Run:** ist jedes PBS erreichbar, darf sein Token alle Aufgaben sehen (sonst plant der Dry-Run dessen Datastores nicht), lassen sich die laufenden Backups aller Online-Nodes lesen, hat jeder Gast ein Ziel oder *kein Backup*, stehen Cluster und Datastores im Dry-Run und ist der Verify-Stand der Snapshots gelistet (wartet auf den nächsten Sync).
- **Für den aktiven Betrieb:** Versionen (PVE ab 8.2, PBS ab 3.4), die Rechte der Tokens (jedes fehlende Recht wird mit Pfad genannt; auf einem PBS vergibt der Dirigent-Modus des Bootstrap-Skripts die nötige Rolle auf den genannten Datastores), PBS-Storages mit Aufbewahrungsgrenze (sie würden einzelne Backups scheitern lassen), je Offsite-Route der Remote und der Besitzer der Backup-Gruppen im Ziel (eine Tatsache, kein Fehler: Sentinels eigene Pulls laufen als der Besitzer der Gruppe) und wie viele Jobs noch über PVE/PBS laufen (das ist heute normal; sie werden beim Umschalten deaktiviert). Neu: *Fremde Aufgaben der Datenspeicher* nennt je Datastore im Dry-Run oder aktiv die aktivierten Prune- und Verify-Jobs mit Zeitplan und den GC-Zeitplan, die nicht Sentinels Kennzeichnung „backup-sentinel“ im Kommentar tragen. Im Dry-Run ist das nur eine Information (*Vor dem aktiven Betrieb muss das weg.*), bei einem aktiven Datastore steht die Zeile auf *Fehlt* (Sentinel und der Job würden doppelt arbeiten); abhelfen: den Job oder GC-Zeitplan am PBS abschalten. Informationszeilen zählen in der Zusammenfassung „N von M bereit“ nicht mit.

Die Liste wird beim Öffnen des Reiters *Bereitschaft* geladen, nicht gespeichert und eine Minute lang wiederverwendet; der Reiter *Bereitschaft* trägt deshalb keine Marke für fehlende Punkte (im aktiven Betrieb wird die Liste einmal im Hintergrund geladen, und eine nicht erfüllte Prüfung setzt ein „!“ an den Reiter *Betrieb*); *Erneut prüfen* fragt die Server noch einmal. Ein *Unbekannt* heißt, dass genau diese Abfrage nicht beantwortet wurde (der Grund steht dabei); der Rest der Liste bleibt gültig.

### Aktiver Betrieb (was Sentinel von allein tut, und wie man es liest)

**Opt-in; mit einem Cluster, Datastore oder einer Route beginnen, aus dem bzw. der sich wiederherstellen lässt.** Für einen Datastore, den ein Admin auf *aktiv* geschaltet hat (in seinem Fenster, das Zahnrad im Diagramm, nach einer Checkliste), führt Sentinel selbst **Prune, Garbage Collection und Verify** aus; die geplanten Jobs dieses Datastores sind währenddessen abgeschaltet und lassen sich wieder einschalten (*Zurückgeben*). Der Schalter des Datastores startet **keine** Backups und keine Syncs (die folgen dem Schalter eines Clusters bzw. einer Route); Sentinel löscht nie einen Snapshot oder eine Gruppe beim Namen, bricht nie eine Garbage Collection oder eine Aufgabe ab, die es nicht selbst gestartet hat, und tut nichts auf einem Datastore, der nicht aktiv ist. Für Dich ändert sich nichts, bis ein Admin einen Datastore aktiv schaltet.

- **Die Statuszeile** (oben im Reiter *Ablauf*, auf der Startseite, solange ein Schalter gesetzt oder ein Datastore aktiv ist, und in *Einstellungen → Ablauf*) sagt *Läuft*, *Pausiert bis …* oder *Gestoppt seit …* (und von wem). *Pausiert*: Nichts Neues startet, was läuft, läuft zu Ende. *Gestoppt*: Nichts Neues startet, Sentinels eigene laufende Verifys werden abgebrochen, eine laufende Garbage Collection nicht. Admins haben die Knöpfe *Pause …*, *Stopp …* und *Weiter*; für alle anderen ist die Zeile eine Information. Der Punkt *Backup* in der Navigation trägt eine kleine Marke, solange Sentinel arbeitet, pausiert oder gestoppt ist. Die globale Pause und der globale Stopp gelten für alles, was Sentinel dirigiert; ein aktiver Cluster hat außerdem eigene.
- **Die Wartungsampel** (die Marke an jedem PBS-Kasten) zeigt, ob man den PBS jetzt neu starten oder warten darf. Admins können dort *Wartung vorbereiten*: Auf diesem PBS startet nichts Neues (weder als Quelle noch als Ziel eines Syncs), bis die Zeit um ist (Standard 2 Stunden) oder jemand *Weiter* wählt; was läuft, läuft zu Ende, und der Dialog sagt, wann der PBS voraussichtlich frei ist.
- **Die Tabelle** der Box *Lauf* (solange nur Dry-Run an ist *Dry-Run*) sagt, was Sentinel entschieden hat und, wo es darauf ankommt, warum: *Prune nach einem neuen Snapshot.*, *Auf dem Datastore läuft eine Garbage Collection: jetzt kein Prune.* Ein Satz, der sagt, etwas sei zurückgehalten worden (*Keine PBS-Registrierung mit Token für diesen Host: nicht gestartet.*, *Der PBS hat dies in der letzten Stunde mangels Rechten abgelehnt: zurückgehalten.*), heißt: Sentinel wollte handeln und konnte noch nicht; der Satz nennt den Grund.
- **Warum etwas fehlschlug.** Endet eine von Sentinel gestartete Aufgabe (Verify, Garbage Collection, Pull, Backup) mit einem Fehler, steht in ihrer Zeile die erste Zeile des Task-Logs, die den Grund nennt, statt nur der Zusammenfassung des PBS (*fehlgeschlagen – verify …/drive-scsi4.img.fidx failed: chunks could not be verified* statt *verification failed - please check the log for details*). Ein Klick auf den Status klappt einen Auszug aus dem Log auf: die Fehlerzeilen und die letzten Zeilen, ausgelassene Stellen als *… n Zeilen ausgelassen …*. Admins lesen mit *Ganzes Log* die letzten 2000 Zeilen live vom PBS bzw. PVE; hat der PBS das Log nicht mehr oder antwortet er nicht, sagt die Box das, der Auszug bleibt. Dasselbe gilt in der aufklappbaren Liste *Geplante Jobs der letzten 24 Stunden*. Ein aufgeklappter Auszug bleibt beim minütlichen Auffrischen offen.
- **Ein fehlgeschlagener Verify wird nicht stur wiederholt.** Ist Sentinels letzter Verify einer Gruppe fehlgeschlagen, startet Sentinel den nächsten erst, wenn sich an der Gruppe etwas geändert hat: ein neuer Snapshot, ein entfernter Snapshot, oder jemand hat einen Snapshot der Gruppe danach verifiziert. Bis dahin steht über der Zeitleiste *Verify von vm/… auf … nicht gestartet: Der letzte Verify dieser Gruppe ist fehlgeschlagen; seitdem hat sich nichts geändert.* (Das gilt auch nach einem Neustart von Sentinel.)
- **Schätzung in der Zeitleiste.** Hinter einer Aufgabe, die Sentinel gestartet hat und die noch läuft, zeichnet die Zeitleiste gestrichelt, wie lange sie voraussichtlich noch dauert (ab *jetzt* bis zum geschätzten Ende; der Tooltip sagt *≈ bis …*). Ein Verify und ein erster Sync werden aus der Größe geschätzt (Tempo des Datastores bzw. Anteil an der Leitung des PBS), sonst gilt die Dauer des letzten Laufs; läuft die Aufgabe länger, sagt der Tooltip das. Fremde Läufe haben keine Schätzung.
- **Gastnamen auf geteilten Datastores.** Läuft auf einem Datastore dieses Schaubilds ein Verify, Prune oder Backup für den Gast eines anderen Clusters, nennt der Tooltip dessen Namen und Cluster (*Verify: Name vm/101 · Cluster*). Belegt wird das über den Namespace, in den nur dieser eine Cluster schreibt, nie über die bloße Nummer. Überall sonst gilt dasselbe: Eine Gruppe (vm/101) steht nie ohne den Namen ihres Gasts da, wo er bekannt ist – in den Tooltips laufender Verifys am Schaubild, in der Wartungsampel eines PBS, in den Bereitschaftslisten, in der Checkliste einer Offsite-Route, im Kasten *Aktiver Betrieb* und in den Benachrichtigungen. Ohne Namen bleibt nur eine Gruppe, die keinem Gast zugeordnet werden kann.
- **Ein Verify wartet auf das Backup von heute Nacht.** Liefe der Verify einer Gruppe noch, wenn ihr nächstes Backup (auf einem Offsite-Datastore: ihr nächster Pull) kommt, startet Sentinel ihn erst nach diesem Schreibvorgang: Ein Verify prüft dann den alten und den neuen Snapshot zusammen, statt fast dieselben Daten zweimal zu lesen. Über der Zeitleiste steht dann je Grund eine Zeile mit der Anzahl, etwa *3 Verifys warten auf das Backup von heute Nacht* (bzw. *… auf den Offsite-Pull*); der Hover nennt die Gruppen je Datastore. Ein Verify, der lange vor dem Backup fertig ist, wartet nicht, ebenso wenig einer, dessen Backup nicht kommt (stündlicher Gast, pausierter oder gestoppter Cluster, Wartungsfenster, ein fehlgeschlagenes Backup in seiner Pause vor dem nächsten Versuch); und er wartet nie länger als das Nachtfenster, höchstens 12 Stunden.
- **Geschützte Snapshots folgen ins Offsite.** Ein Snapshot, der am Backup-Ziel geschützt ist, wird auch an seiner Offsite-Kopie geschützt (ein Sync überträgt die Markierung nicht); ein geschützter Snapshot ohne Offsite-Kopie steht unter *Bereitschaft* und wird einmal gemeldet.
- **Was nicht gepruned wird:** Sentinel prunt die Backups eines Gasts ohne Backup-Ziel (kein Backup, Template, Ziel unbekannt) nicht, und zwar in den Namespaces, in die sein Cluster sichert, und in deren Offsite-Kopien; ein später angelegter Namespace wird nicht gepruned, bis ein Admin seine Aufbewahrung setzt.
- **Läuft Sentinel nicht,** prunt ein Notfall-Prune-Job je Namespace am PBS einmal, 7 Tage nach Sentinels letztem Lebenszeichen, mit der großzügigsten dort geltenden Aufbewahrung; Sentinel schiebt ihn jeden Tag weiter, solange es läuft.
- **Benachrichtigungen** kommen bei einer fehlgeschlagenen Garbage Collection, einem beschädigten Snapshot, den Sentinels Verify fand, einem Verify, der mit einem Fehler endete oder ohne Wirkung blieb, einer überfälligen Garbage Collection, einem Notfall-Prune-Job, der lief oder nicht weitergeschoben wird, und einem geschützten Snapshot ohne Offsite-Kopie. Jeder fehlgeschlagene Verify Sentinels meldet sich genau einmal: als *Beschädigter Snapshot*, wenn der PBS einen Snapshot der Gruppe durch genau diesen Verify als fehlgeschlagen markiert, sonst als *Verify fehlgeschlagen*. Meldungen zu fehlgeschlagenen Aufgaben tragen unter *Aus dem Task-Log:* bis zu fünf Fehlerzeilen des Logs.

Wie ein Admin das einrichtet, mit den nötigen Rechten, steht im Admin-Handbuch unter *Aktiver Betrieb je Datastore*.

**Offsite-Routen (opt-in):** Eine Route hat ihren eigenen Schalter *Aus / Dry-Run / Aktiv* (im Fenster des Datastores). Ist sie aktiv, zieht Sentinel jeden Gast der Route einmal pro Zyklus selbst, innerhalb der Fenster, mit eigenen Sync-Jobs ohne Zeitplan (`bs-pull-…`); die alten Sync-Jobs der Route haben dann keinen Zeitplan, und ein Notfall-Sync-Job (`bs-esync-…`) feuert einmal, falls Sentinel ausfällt. In der Zeitleiste erscheinen eigene Pulls auf der Spur des Offsite-Datastores als volle Balken mit *S*. Details: Admin-Handbuch, *Offsite-Routen selbst ziehen*.

### Takt „alle N Stunden“ (stündliche Backups tagsüber)

Wichtige Gäste können tagsüber öfter gesichert werden. So stellst Du es ein (nur Admins): Zeile des Gasts aufklappen (oder mehrere Gäste auswählen und *Takt setzen…*), bei *Takt* **alle N Stunden (tagsüber)** wählen, den **Abstand** (alle 1 bis 12 Stunden) und ob der Gast **zusätzlich nachts gesichert** wird (Standard: ja). Das Tagesfenster gilt für den ganzen Cluster: *Stündlich ab* / *Stündlich bis* in der Box *Ablauf* im Reiter *Einstellungen* (Standard 07:00–19:00). Die Aufbewahrung des Gasts (oder seines Namespace) muss **stündliche** Snapshots behalten (keep-hourly) – sonst lehnt das Formular den Takt ab.

Was es tut: Sentinel sichert den Gast ab Fensterbeginn im gewählten Abstand (07:00, 09:00, … bei „alle 2 h“), nur innerhalb des Fensters und nur, wenn der Cluster aktiv ist. Was es nicht tut: Ein verpasster Lauf wird nicht nachgeholt (der nächste zählt) und nicht gemeldet – erst wenn den ganzen Tag kein Lauf gelang, kommt eine Meldung. Offsite-Kopien werden nicht stündlich gezogen, die Notfall-Backup-Jobs sichern den Gast täglich, und die Überwachung erwartet weiter ein tägliches Backup. Die Nacht-Zeile im Reiter *Ablauf* zählt nur die Nacht; darunter steht *Tagsüber: X von Y stündlichen Läufen gesichert, Z fehlgeschlagen.*

**Braucht Aufmerksamkeit:** Schlug Sentinels Backup eines Gasts in einer Nacht zweimal fehl oder lehnte PVE den Start ab, trägt der Gast in der Tabelle die rote Markierung *braucht Aufmerksamkeit*. Ein Admin quittiert sie in der aufgeklappten Zeile mit *Gesehen*.

### Wartungsfenster

Ein Wartungsfenster ist eine **geplante Pause eines Clusters mit Grund**, einmalig (Datum und Uhrzeit) oder wöchentlich (Wochentag und Uhrzeit), 15 Minuten bis 7 Tage lang. Anlegen, ändern, löschen und vorzeitig beenden dürfen dieselben, die den Cluster pausieren dürfen: Admins. Die Box *Wartungsfenster* steht im eigenen Reiter *Wartung* (nach *Ablauf*); die Erklärung steckt hinter dem *?* an der Überschrift. Darin: die Liste der Fenster (nächstes Mal, Art – *einmalig* oder *wöchentlich Di 22:00* –, Dauer, Grund, wer), je Fenster *Bearbeiten* und *Löschen* (mit Rückfrage), darunter *Wartungsfenster anlegen* mit Dauer 1 h, 2 h, 4 h, 8 h oder *eigene …* (Stunden und Minuten). Zeiten gelten in der Zeitzone der App; ein wöchentliches Fenster folgt der Ortszeit auch über die Zeitumstellung (ein Beginn in der übersprungenen Stunde rückt auf die nächste gültige Zeit, die doppelte Stunde zählt einmal, die Dauer ist echte Zeit). Vergangene einmalige Fenster stehen eingeklappt unter *Vergangene* und werden 90 Tage nach ihrem Ende gelöscht.

Was es tut: Während ein Fenster läuft, startet Sentinel **keine Backups** dieses Clusters (auch keine stündlichen) und **keine Offsite-Pulls** seiner Gäste – wie bei der Pause. Was läuft, läuft zu Ende, nichts wird abgebrochen. Prune, Garbage Collection und Verify der Datastores laufen weiter, und die Notfall-Backup-Jobs werden weiter vorgeschoben (sie feuern nicht in der Wartung). Danach startet Sentinel die fälligen Backups, solange das Nachtfenster noch offen ist, sonst in der nächsten Nacht; auch der Dry-Run plant nichts in ein Fenster hinein. Überlappende Fenster gelten als eine Wartung.

Woran man es sieht: Im Reiter *Ablauf* steht *Wartung bis 01:00 – Firmware-Update* mit *Verlängern um + 30 min / + 1 h / + 2 h* (verlängert nur das laufende Vorkommen, mehrfach klickbar, zusammen höchstens 7 Tage; ein wöchentliches Fenster hat nächste Woche wieder seine normale Dauer) und dem Knopf *Wartung beenden* (beendet nur das laufende Vorkommen, ein wöchentliches Fenster kommt nächste Woche wieder; eine von Hand gesetzte Pause oder ein Stopp bleiben, ein Stopp hat in der Zeile Vorrang). Dieselbe Zeile steht oben im Reiter *Wartung*. Läuft noch ein Backup des Clusters, steht darunter *Noch laufend: Backup von … seit …*. In der Zeitleiste ist die Wartung ein schraffiertes Band (in der Zeitachse und hinter den Knoten-Spuren; Tooltip *Wartung: Grund · von–bis*), auf der Startseite und im Kopf der Clusterseite steht hinter dem Clusternamen ein Schraubenschlüssel je Wartungsfenster: grau für ein geplantes (einmalig oder wöchentlich; der Tooltip nennt Termin, Dauer und Grund), in der Farbe des Schilds und bewegt, solange es läuft. Für Admins führt ein Klick zum Bearbeiten dieses Fensters im Reiter *Wartung*. Ein Backup, das wegen der Wartung nicht lief, ist **kein Alarm**: keine Meldung „Backup verpasst“ für eine Nacht, in die ein Fenster fiel, keine Meldung für einen stündlichen Gast, dessen Läufe alle in einem Fenster lagen; die Nacht-Zeile nennt den Gast mit *Wartung bis …: Grund*. Anlegen, Ändern, Löschen und Beenden stehen im Änderungsprotokoll und im Anhang „Ablauf“ des Berichts (ohne den Grund).

### Statistik-Kacheln

Interaktive Statistik-Kacheln zeigen Node-Anzahl, VM-Anzahl, Kritisch/Warnung-Zähler, Verschlüsselungsgrad und Restore-fällig-Anzahl. Klicken Sie auf eine Kachel, um die VM-Tabelle darunter auf passende Zeilen zu filtern (aus einem anderen Reiter wechselt sie zuerst zur *Übersicht*).

### Warnung bei unverschlüsselten Backups

Falls VMs unverschlüsselte Backups haben, listet ein aufklappbarer Warnbereich die betroffenen VMs mit dem Datum des letzten unverschlüsselten Backups auf.

### VM-Tabelle

Die Haupttabelle listet jede VM im Cluster mit sortierbaren Spalten:

| Spalte         | Beschreibung                                                |
|----------------|-------------------------------------------------------------|
| 🖥 / 📦         | Gast-Symbol: Monitor = VM, Kiste = Container. Die Farbe ist der Status: grün = alles in Ordnung und mindestens 2 Backup-Standorte, blau = in Ordnung, aber nur ein Backup-Standort (Info, kein Problem), gelb = Warnung, rot = kritisch (schlechtester Wert aus Backup-Alter und Verify); ausgegraut = VM gelöscht. Der Tooltip nennt die Gründe |
| HA             | Der Gast wird von PVE-HA verwaltet. Mit Rahmen, wenn er nur auf bestimmten Nodes laufen darf (oder auf bestimmten nie). Der Tooltip nennt HA-Zustand und Nodes, z. B. „Darf nur laufen auf: pve1 (2), pve2“ (Zahl = Priorität); Quelle sind die Node-Affinity-Regeln (PVE 9) bzw. die HA-Gruppe (ältere PVE) |
| TPL            | Der Gast ist eine Vorlage (Template) in PVE: läuft nicht, dient zum Klonen. Dezent ausgegraut |
| VM             | Gastname; ein kleines **w** bzw. **–** zeigt wöchentliche Backups bzw. „kein Backup vorgesehen“ |
| Node           | Der Proxmox-Node, auf dem die VM läuft                     |
| VMID           | Proxmox-VM-ID                                               |
| Letztes Backup | Zeitstempel des jüngsten Backups; laufende Backups werden in der Zeile als Fortschritt angezeigt |
| 30 Tage        | Ein Balken pro Tag (grün = OK, orange = inzwischen gelöscht, rot = fehlgeschlagen, grau = kein Backup). Bei schmalem Fenster zeigt die Leiste weniger Tage statt dünnerer Balken; die Überschrift nennt dann die Anzahl |
| Schutz         | Quelle (PBS/lokal), Anzahl Server, die ein Backup halten (**×2**; aktuell = 7 Tage, 9 bei wöchentlichem Sync-Job) und Verify-Status (**✓**/**?**/**✗**). Nur umrandet, wenn alles passt; farbig bei Warnung/Fehler |
| Restore-Test   | „fällig in N T“, **offen** (noch nie getestet), „N T überfällig“ oder „–“ (kein Test vorgesehen). Der Tooltip zeigt den letzten Test |

Die Zeilen sind abwechselnd hinterlegt. **Ein Klick auf eine Zeile** (erkennbar am ▶ vor dem VM-Namen) öffnet darunter die Details: die Einstellungen der VM, den Verlauf der letzten 30 Tage mit einem Balken pro Tag (Größe, Dauer, Durchsatz, wiederverwendete Daten) und ihre letzten 10 Restore-Tests – automatische Läufe mit jedem Ergebnis (auch abgebrochen oder Fehler) samt Auslöser, Dauer (Phasen im Tooltip), Checks und Log sowie manuell dokumentierte Tests. Zugeklappt wird mit **Einklappen**, einem Klick auf eine freie Stelle der Details oder erneut auf die Zeile.

**Node-Filterleiste** -- Buttons oberhalb der Tabelle filtern VMs nach Node. **Probleme (n)** am Ende zeigt nur VMs mit einem Problem: Backup kritisch oder Warnung, Restore-Test kritisch überfällig, oder Verify fehlgeschlagen bzw. seit über 30 Tagen nicht verifiziert. Eine nie getestete VM („offen“) zählt allein nicht; n ist die Zahl dieser VMs.

**Sortierung** -- Klicken Sie auf einen Spaltenkopf, um auf-/absteigend zu sortieren.

**Backup-Takt** -- Im Kasten *Backup-Einstellungen* in den Details einer VM (Klick auf die Zeile) lässt sich der automatisch erkannte Takt überschreiben (täglich / wöchentlich; *kein Backup* beim Ziel). Er gilt für die Überwachung und den Conductor zugleich.

**Restore-Test-Fälligkeit** -- Die Restore-Test-Spalte warnt rechtzeitig vor Ablauf des Test-Intervalls. Der Vorlauf richtet sich nach dem Intervall: bei **jährlichen** Intervallen erscheint die **Warnung 1 Monat** vorher, bei **quartalsweisen** (oder kürzeren) Intervallen **2 Wochen** vorher. Nach Ablauf des Intervalls wird der Eintrag rot („N T überfällig“). Der Tooltip zeigt das Ergebnis des letzten Laufs mit Datum und getrennt davon den letzten gültigen Test (bestanden, eingeschränkt oder manuell dokumentiert) – nur dieser setzt die Fälligkeit zurück, ein abgebrochener oder fehlgeschlagener Lauf nicht. Die Symbole von links: **Uhr** = automatischer Restore-Test an (blau) oder aus (grau), dann der Turnus, der Punkt für das jüngste Ergebnis (letzter Lauf oder letzter gültiger Test, je nachdem, was neuer ist; ein abgebrochener Lauf zählt dafür nicht) und rechts der **Kreispfeil** für den aktuellen Stand — steht er still, wartet die VM in der Warteschlange; dreht er sich, läuft ihr Restore gerade. Ganz rechts zeigt eine **Stoppuhr mit +**, dass für die VM ein eigener Timeout eingestellt ist; der Tooltip nennt die Minuten.

**Restore-Intervall** -- In den Details einer VM legt ein Auswahlfeld fest, wie oft eine VM getestet werden muss: **90 T**, **180 T** (Standard), **365 T** oder **kein** Test nötig. Bei wöchentlichen Backups gelten mindestens 365 Tage. Eine VM, die noch nie getestet wurde, steht auf **offen**: Sie zählt als fällig, aber nicht als kritisch überfällig. Im Formular *Restore-Test dokumentieren* lassen sich mehrere VMs auf einmal auswählen (Strg/⌘), z. B. für eine komplette Restore-Übung.

**Zweitkopie und Verify** -- Die Pill in der Spalte Schutz zeigt, auf wie vielen Servern Backups des Gasts liegen (z. B. **×2**), und den Verify-Status des PBS: **✓** verifiziert, **?** seit über 30 Tagen nicht verifiziert, **✗** Verify fehlgeschlagen. Grün = mindestens 2 Server mit aktueller Kopie und verifiziert; gelb = eine Zweitkopie ist veraltet (ihr Sync läuft nicht mehr); blau = ein Server und verifiziert (in Ordnung, nur ohne Zweitkopie); gelb = nicht verifiziert; rot = Verify fehlgeschlagen (dazu kommt eine Benachrichtigung). Ein fehlgeschlagener Verify zählt, bis ein späteres Backup erfolgreich verifiziert ist; ein neueres, noch nicht verifiziertes Backup reicht nicht, weil es die meisten Chunks mit dem fehlerhaften teilt. Ein PBS zählt als ein Server, auch wenn er in PVE unter einem anderen Storage-Namen, per IP oder ohne Fingerabdruck (z. B. mit ACME-Zertifikat) eingetragen ist: Backup Sentinel ordnet den PVE-Storage der registrierten PBS-Verbindung zu (Fingerabdruck, Hostname, Kurzname oder aufgelöste IP) und zeigt im Tooltip die Servernamen. Als aktuell zählt eine Kopie, wenn ihr letztes Backup höchstens 7 Tage alt ist; wird der Server von einem wöchentlichen Sync-Job beliefert, 9 Tage (eine Woche zwischen den Kopien plus Backup-Tag und Puffer). Eine ältere Kopie zählt bei **×N** mit, die Pill wird dann aber gelb, bis wieder 2 Server aktuell sind. Der Tooltip nennt je Server die letzte Kopie und markiert zu alte als „veraltet“. Ein Backup, das gerade noch synchronisiert oder geschrieben wird, zählt erst als Kopie, wenn es fertig ist (PBS kennt seine Größe erst am Ende); bis dahin wird es auch nicht für einen Restore-Test angeboten. Ziel-Namespaces von Sync-Jobs, die Backups dieses Clusters kopieren, liest Backup Sentinel automatisch mit.

**Backup-Ziele und Replikation** -- Rechts im Cluster-Kopf zeigt ein Schaubild, wohin die Backups gehen: vom Cluster (PVE) zu den Datastores, in die PVE direkt sichert (laut PBS-Storages in der PVE-Konfiguration), und von dort über die Sync-Jobs der PBS weiter zu ihren Kopien (Pull, Push und lokale Syncs; gestrichelte Linie, blau = letzter Lauf OK, gelb = mit Warnungen, rot = fehlgeschlagen, grau = noch nie gelaufen). Direkte Verbindungen sind breite Leitungen mit gefüllter Pfeilspitze in Datenrichtung, Replikationen bestehen aus Blöcken; Linien, die außen herum laufen, sind dünn. In Ruhe sind die Leitungen gedämpft und stehen still. Läuft ein Backup oder ein Sync, leuchtet seine Leitung auf, bei einem Backup wandern Chevrons (›) durch die Leitung bis in die Pfeilspitze (die Linie zu den Storages, in die die Backup-Jobs der VM schreiben), bei einer Replikation bewegen sich die Blöcke und ein weicher Lichtstreifen läuft hindurch. Alle Animationen laufen im Takt der Uhr: Das Nachladen alle 30 Sekunden oder ein Neuladen der Seite setzt sie nicht zurück, sie laufen nahtlos weiter. „PVE · n VMs“ zählt nur direkte Backups laut den Backup-Jobs von PVE (Auswahl nach VMIDs, alle mit Ausschlüssen, Pool, Node); Kopien, die ein Sync-Job in denselben Datastore holt, zählen nicht. Ein in PVE eingetragener Storage ohne Backup-Job bekommt keine PVE-Linie. Daneben zeigt „Sync · n VMs“ bei einem Datastore, in den Sync-Jobs kopieren, wie viele Gäste dieses Clusters dort eine aktuelle Kopie liegen haben, ohne die direkt dorthin gesicherten (Stand des letzten Syncs). Aktuell heißt wie in der Schutz-Spalte: höchstens 7 Tage alt, bei wöchentlichen Sync-Jobs 9. Gäste, von denen dort nur ältere Kopien liegen – der Sync bringt sie nicht mehr –, stehen gelb als „n veraltet“ dahinter; der Tooltip nennt sie mit dem Datum ihrer letzten Kopie. Ein laufender Sync zeigt in seiner eigenen Zeile unter dem Ziel-Datastore einen kleinen drehenden Ring mit seinem Fortschritt (aus dem Task-Log des PBS, alle 30 Sekunden nachgeladen); laufen mehrere Syncs in denselben Datastore, steht jeder mit seinem Ring untereinander. „Läuft seit“ steht im Tooltip des Rings. Ist der Sync fertig, zeigt die Zeile wieder Haken und „gerade fertig“. Zwischen zwei Kästen gibt es immer genau eine waagerechte Verbindung, auch wenn mehrere Datastores oder Jobs dazwischen liegen; sie zeigt den auffälligsten Zustand (läuft vor fehlgeschlagen, Warnung, OK). Ein PBS kann dabei für einen Datastore Primärziel und für einen anderen Kopie sein; sichern sich zwei PBS gegenseitig, gibt es Pfeile in beide Richtungen. Kopien werden je Namespace verfolgt, sodass ein Datastore mit den Kopien mehrerer Cluster nur die eigenen zeigt. Der Sync-Status steckt im Symbol vor dem Cluster-Namen (PVE) und vor dem Namen jedes PBS (Farben wie auf der Übersicht); der Tooltip zeigt Zustand und Zeit, ein Klick öffnet das Sync-Log. Das Schaubild wird bei jedem Sync vorberechnet, damit die Seite schnell lädt. Unter jeder Kopie stehen Quelle (mit Namespace, falls gesetzt) und letzter Lauf, im Tooltip Zeitplan, Namespaces und nächster Lauf. PBS, die nicht in Backup Sentinel registriert sind, erscheinen gestrichelt mit dem Namen aus der Remote-Konfiguration und ohne Belegung.

**Garbage Collection und Verify** -- Führt ein PBS gerade eine Garbage Collection oder eine Verifizierung aus, bewegt sich sein Symbol (im Schaubild und in der Übersicht): Die obere Scheibe dreht sich bei einer Garbage Collection, eine Linie fährt bei einem Verify durch das Symbol, und je laufender Art kreist ein Bogen darum. Am betroffenen Datastore liegt dann ein dünner Fortschrittsring um den Belegungsring – durchgezogen für Verify, gestrichelt für Garbage Collection, in zwei eigenen Farben. Der Tooltip nennt Start und Laufzeit, den Fortschritt, wie PBS ihn protokolliert (Verify: Prozent und fertige von allen Gruppen, dazu die Gruppe, die gerade geprüft wird; Garbage Collection: Phase und Prozent, beim Markieren dazu die Indexdateien), und die Dauer des letzten Laufs. Das voraussichtliche Ende eines Verify ist hochgerechnet und grob: PBS zählt Gruppen, nicht Datenmenge, und überspringt kürzlich geprüfte Snapshots. Das Ende einer Garbage Collection wird aus den Zeiten ihres Logs hochgerechnet: beim Aufräumen (Phase 2) aus dem Tempo dieser Phase, das gleichmäßig ist; beim Markieren (Phase 1) aus dem bisherigen Tempo plus der Dauer, die das Aufräumen beim letzten Lauf brauchte – das ist grob, weil Indexdateien verschieden groß sind, und ohne früheren Lauf gibt es noch keine Hochrechnung. Dasselbe (Phase, Prozent, hochgerechnetes Ende) steht im Tab *Ablauf* am Balken der laufenden Garbage Collection. Am Balken eines laufenden Pulls von Sentinel steht dort, welche Disk gerade gezogen wird und seit wann, und für jede fertige Disk Menge und Tempo. Einen Prozentwert innerhalb einer Disk gibt es nicht: PBS protokolliert beim Pull nur Beginn und Ende jeder Disk. Es zählen nur die Datastores im Schaubild des Clusters, also die, auf denen seine Backups oder deren Kopien liegen; was der PBS auf anderen Datastores tut, wird nicht angezeigt. Angezeigt werden Verify-Jobs, manuell gestartete Verifizierungen (Datastore, Namespace, Gruppe, Snapshot) und Garbage Collections, keine Prune-Jobs. Abgefragt wird nur, solange eine Seite sichtbar geöffnet ist (alle 30 s, je PBS höchstens einmal); in einem Tab im Hintergrund oder ohne offene Seite geht keine Anfrage an die PBS. Teilen sich mehrere Cluster einen Datastore, zeigt jeder Cluster nur die Verifys seiner eigenen Namespaces (seit v4.17.0); eine Garbage Collection zeigt jeder, weil sie den ganzen Datastore betrifft. Eine Gruppe steht im Tooltip immer mit dem Namen des Gasts und dem Datum des Snapshots.

**PBS-Speicherplatz** -- Jeder Datastore im Schaubild ist ein Ring mit seiner Belegung und, falls er voll läuft, der Prognose des PBS („voll ca. 04/27“). Gelb ab 80 % oder voll in ≤ 60 Tagen, rot ab 90 % oder voll in ≤ 14 Tagen (dann auch als Benachrichtigung). Läuft ein Datastore laut Prognose in den nächsten 30 Tagen voll, steht ein Warndreieck neben dem Namen (gelb, rot ab ≤ 14 Tagen; Tooltip: Tage und Datum). Eine Prognose in der Vergangenheit (sinkende Belegung) wird ignoriert, ebenso jede Prognose, solange der Datastore unter 50 % belegt ist.

**Wartungsstatus** -- Jeder registrierte PBS im Schaubild trägt eine Marke mit einem Wort, die zeigt, ob man ihn gerade neu starten oder warten darf: *Frei* (grün: nichts läuft und nichts steht in der nächsten Stunde an), *Beschäftigt* (gelb: nur ein Verify einer Gruppe, ein Prune oder ein Backup läuft oder steht an, das ist günstig zu wiederholen), *Nicht unterbrechen* (rot: ein Sync läuft, auch wenn ein anderer PBS von diesem zieht, eine Garbage Collection („ein Abbruch verliert alles“) oder ein Restore) und *Nicht lesbar* (grau: der letzte Zyklus konnte den PBS nicht lesen, ob dort etwas läuft, ist unbekannt). Ein Klick auf die Marke öffnet *Wartungsstatus – <PBS>*: was gerade läuft und seit wann, was ein Abbruch kostet und was in der nächsten Stunde ansteht. Die Marke ist nur lesend und für jede Rolle sichtbar. Sie erscheint nur, solange ein Cluster oder ein Datastore im Dry-Run oder ein Datastore aktiv ist und der letzte Blick höchstens 5 Minuten alt ist (der Dialog nennt *Stand des letzten Zyklus*). Sie kann nicht wissen, was die eigenen Zeitpläne des PBS oder die Jobs von PVE später starten.

**Laufende Backups** -- Über der Tabelle erscheint für jedes gerade laufende Backup eine Kachel mit Fortschrittsring, geschriebener Datenmenge, voraussichtlichem Ende und Durchsatz (↓ Lesen, ↑ Schreiben, ⇅ wenn beides gleich ist); der ganze Ring dreht sich langsam und pulsiert, sodass auch ein Bogen von wenigen Prozent sichtbar wandert. Das voraussichtliche Ende trennt bei einem vollständigen Lesedurchlauf (Dirty-Bitmap ungültig oder neu) echte Daten von leerem Platz: Leere Bereiche laufen mit mehreren GiB/s durch, Daten mit der Geschwindigkeit des Storage. Gerechnet wird die restliche Datenmenge mit der aktuellen Datenrate (Median der letzten 30 Minuten), nicht mit dem Schnitt des ganzen Laufs – nach einem großen leeren Bereich wäre der viel zu optimistisch. Wie viele Daten noch kommen, liefert bei dateibasierten Storages (qcow2/raw auf Verzeichnis, NFS, CIFS) die belegte Größe der Disks; ohne sie wird angenommen, dass der Rest dasselbe Verhältnis aus Daten und leerem Platz hat wie das bisher Gelesene. Darunter zeigt eine Disk-Leiste (wie bei laufenden Restores) jede Disk mit ihrer Größe und Storage-Farbe, gefüllt bis zu dem Teil, der schon gesichert ist; die Disk in Arbeit pulsiert an ihrer Kante. PVE sichert die Disks nacheinander, in der Reihenfolge des Logs („include disk …“). Bei einem inkrementellen Lauf zählt je Disk nur ihr geänderter Anteil (Dirty-Bitmap), eine unveränderte Disk ist sofort voll. Läuft ein Backup deutlich länger als üblich, steht „langsam, sonst 40 min“ darunter. Ein Klick springt zur VM. In der Tabelle ist die Zeile bis zum aktuellen Prozentwert eingefärbt und links blau markiert; der Hinweis zeigt Start, ETA und Datenmenge. Die Anzeige aktualisiert sich alle 30 Sekunden, ohne die Seite neu zu laden; die Seite selbst wartet nie auf PVE, sondern holt den Fortschritt direkt nach dem Laden nach. Auf der Übersicht zeigt jede Cluster-Zeile, wie viele Backups laufen (liegt nichts Aktuelles vor, wartet die Seite dafür bis zu 4 Sekunden auf PVE), und „1 Replikation“, solange ein Sync-Job eines PBS in die Datastores des Clusters kopiert (Tooltip: Quelle → Ziel).

**Gelöschte VMs** -- VMs, die im Proxmox-Cluster nicht mehr existieren, erscheinen ausgegraut mit dem Badge **gelöscht** (Tooltip: seit wann), solange noch Backups von ihnen vorhanden sind. Sie lösen keine Backup- oder Restore-Warnungen aus. Sobald keine Backups mehr existieren, wird die VM beim nächsten Sync samt Restore-Test-Historie aus der Datenbank entfernt -- allerdings nur, wenn in diesem Sync alle PVE-Nodes, -Speicher und PBS-Datastores erreichbar waren.

**Gelöschte Gäste und der Dirigent (seit v3.43.11)** -- Ein Gast gilt als *nicht mehr in PVE*, wenn ihn der letzte erfolgreiche PVE-Sync nicht mehr gelistet hat – nie nur deshalb, weil sein Knoten offline ist, und nie nach einem Sync, der gar keinen Gast lieferte. Sentinel plant ihn dann nicht mehr (auch nicht im Dry-Run), zählt ihn in der Nacht-Zeile nicht als fällig und meldet kein zu altes Backup. Der Reiter *Bereitschaft* listet ihn in der Box **In PVE nicht mehr vorhanden** (unter den Kästen *Bereitschaft* und *PVE prunt selbst*) mit letztem Backup, Ablageort (PBS | Datastore | Namespace, Snapshots, belegter Platz soweit gezählt). Sentinel behält diese Backups und löscht sie nie; wer den Platz braucht, entfernt die Backup-Gruppe im PBS von Hand – Prune verkleinert sie nicht mehr, da kein neues Backup hinzukommt. Taucht dieselbe VMID wieder auf, ist es ein normaler Gast. Unter der Nacht-Zeile stehen die offenen und fehlgeschlagenen Gäste mit Namen und Grund.

**Mobile Ansicht** -- Auf schmalen Bildschirmen (Smartphone) wird die Tabelle automatisch in Karten umgewandelt: pro VM eine Karte mit beschrifteten Feldern, sodass nichts horizontal weggescrollt werden muss.

### Restore-Tests von Hand dokumentieren (Restore-Bereich)

Restore-Tests, die nicht die Automatik gefahren hat (eine Restore-Übung, eine von Hand zurückgespielte Datei), werden auf der Seite **Restore** (`/restore`) dokumentiert, in der Box *Manuelle Restore-Tests dokumentieren* unter dem Verlauf der Läufe. Operatoren und Admins sehen sie, Viewer nicht.

1. Einen oder mehrere Gäste auswählen. Die Liste enthält die Gäste aller Cluster, nach Clustername gruppiert (Mehrfachauswahl mit Strg/⌘); eine Übung über mehrere Cluster ist so ein einziger Eintrag.
2. Testdatum wählen.
3. Ergebnis auswählen: **Bestanden**, **Eingeschränkt** (teilweise erfolgreich) oder **Fehlgeschlagen**.
4. Recovery-Art auswählen: **Vollständig** (komplette VM-Wiederherstellung), **Teilweise** (partielle Daten) oder **Dateibasiert** (einzelne Datei).
5. Dauer in Minuten eingeben und optional einen Nachweis bzw. ein Log notieren.
6. Speichern.

Jeder Gast bekommt einen eigenen Test; die Eingabe wird zuerst als Ganzes geprüft, ein Fehler speichert also nichts. Jeder gespeicherte Test steht im Audit-Log und zählt sofort in den VM-Tabellen, Kacheln und Berichten. Die Box *Manuell dokumentierte Tests* unter dem Formular listet die letzten 20 über alle Cluster (VM, Cluster, Datum, Größe, Dauer, Status, Notiz); was die Automatik gefahren hat, steht im Verlauf darüber.

---

## Berichte

Die Berichtsseite (`/reports`) erstellt den **NIS2-Nachweis** zur Datensicherung (NIS2 Art. 21 (2) c, BSIG § 30 (1) Nr. 3): Er belegt lückenlose Backups und protokollierte Restore-Tests. Der Bericht richtet sich an IT-Leitung, Geschäftsführung und Auditoren: vorne eine Management-Zusammenfassung, dahinter die Belege.

### Die beiden Kennzahlen

- **Backup-Lückenlosigkeit** -- Anteil der Zeit, in der jede VM ein erfolgreiches Backup hatte, das nicht älter als ihr RPO war (Richtlinie der VM, Standard 24 h). Gemessen wird jede VM mit Backup-Pflicht, auch VMs ohne eingerichteten Backup-Job (wie täglich), ab dem Zeitpunkt, an dem Backup Sentinel sie zuerst gesehen hat. Durch Aufbewahrung später gelöschte Backups zählen mit. Eine **Lücke** liegt erst vor, wenn zwischen zwei erfolgreichen Backups mehr als **RPO + 12 h** liegen; verschobene Startzeiten zählen also nicht. Liegt eine Lücke vor, zählt die gesamte Zeit über dem RPO. **Wöchentlich gesicherte VMs** sind nahezu zustandslos: Für sie genügt ein erfolgreiches Backup im Monat; fehlt es, ist der ganze Monat eine Lücke (im laufenden Monat gilt auch ein höchstens 31 Tage altes Backup). Ziel ≥ 99 %, Hinweis ab 98 %.
- **Restore-Nachweis** -- Anteil der testpflichtigen VMs mit bestandenem (oder eingeschränkt bestandenem) Restore-Test innerhalb ihres Prüfintervalls (Turnus der VM), automatisch oder dokumentiert, am letzten Tag des Zeitraums. Ziel ≥ 90 %, Hinweis ab 80 %. Ein nicht voll bestandener Versuch entfällt im ganzen Bericht, wenn dieselbe VM danach im selben Monat einen Test bestanden hat.

Prozentwerte sind ganze Zahlen und werden **abgeschnitten, nie aufgerundet**: 100 % steht nur, wenn nichts gefehlt hat. Die Farbe richtet sich nach der gedruckten Zahl. Die Gesamtbewertung („Erfüllt“, „Erfüllt mit Hinweisen“, „Handlungsbedarf“) ist die schlechtere der beiden Kennzahlen. Ist eine VM am Ende des Zeitraums außerhalb ihres RPO, lautet sie mindestens „Hinweis“.

### Die Seite

Oben stehen die Werte des laufenden Monats bis heute: Lückenlosigkeit, Restore-Nachweis, Lücken, VMs ohne gültigen Test und die Gesamtbewertung. **Vorschau** öffnet den Bericht im Browser. **Zwischenbericht erstellen** archiviert den aktuellen Stand als PDF. Darunter steht je Cluster eine Zeile mit denselben Kacheln und der Bewertung; die Kachel **Vorschau** zeigt den Bericht nur dieses Clusters.

### Der Bericht (PDF)

1. **Gesamtübersicht** -- Bewertung in Klartext, die beiden Kennzahlen als Ringe mit Ziel, vier Zahlen (erfolgreiche Backups, Lücken, bestandene Restore-Tests mit Ø Dauer, VMs ohne gültigen Test), der Verlauf beider Kennzahlen über 12 Monate (Achse immer ab 0 %; Monate vor Beginn der Aufzeichnung bleiben leer, nie 0 %), eine Tabelle der Cluster mit Ampel.
2. **Je Cluster eine Seite** -- Bewertung, Kennzahlen, der Verlauf beider Kennzahlen über 12 Monate, ein Streifen mit der Lückenlosigkeit je Tag, die Lücken über RPO (letztes Backup davor, nächstes Backup, Stunden über RPO), der Teststatus der VMs (gültig, überfällig, nie getestet), die fälligen Tests und die Restore-Tests des Zeitraums.
3. **Anhang** -- alle Lücken, das vollständige **Restore-Testprotokoll** (jeder abgeschlossene Test mit dem Datum des Snapshots, Ergebnis, Dauer und jeder einzelnen Prüfung samt Ergebnis: ICMP, ARP und jeder TCP-Port), der **Backup-Kalender** je VM und Tag sowie eine Seite zur **Methode**.
4. **Anhang „Ablauf: was Sentinel selbst ausgeführt hat“** (nur wenn Sentinel im Zeitraum etwas selbst ausgeführt, absichtlich zurückgehalten oder geschaltet hat) -- je Datastore eine Tabelle: ausgeführt, fehlgeschlagen, abgebrochen, Ergebnis unbekannt, zurückgehalten und Erfolg in Prozent (ganz, abgeschnitten) je Art (Backup, Sync, Verify, GC, Prune, Schutz, Restore-Test); ein fehlgeschlagener Versuch zählt nicht, wenn er später im Zeitraum gelang (Verify und Schutz: derselbe Snapshot; Backup, GC und Prune: dieselbe Gruppe innerhalb von 24 Stunden). Ein Backup, das auf seinen Node, einen freien Platz, das Ergebnis seines letzten Laufs, das Nachtfenster oder die Sperre in PVE wartet, zählt als zurückgehalten. Darunter jede Schaltung und Übernahme mit Datum (ohne Uhrzeit), Ziel und Änderung, ohne Fehlertexte – für einen Cluster auch seine Übernahme und Rückgabe mit den abgeschalteten bzw. wieder eingeschalteten PVE-Backup-Jobs und den angelegten bzw. entfernten Notfall-Backup-Jobs (mit ID) sowie seine Pause und sein Stopp; für eine Route ihre Übernahme und Rückgabe mit den PBS-Sync-Jobs, deren Zeitplan entfernt bzw. wiederhergestellt wurde, dem Notfall-Sync-Job und ihrem Modus. Ein Pull, der auf den Schalter der Route, einen freien Platz, einen Namespace-Pull, ein belegtes Ende, seine Wartezeit nach einem Fehler oder einen gestoppten Cluster wartet, zählt als zurückgehalten; einer, der den Besitzer der Gruppe nicht lesen konnte oder einen Zeitplan an seinem Slot-Job fand, als fehlgeschlagen. Der Wochenbericht hat dazu je Datastore eine Zeile („1× GC · 3× Prune · 1 fehlgeschlagen · 2× zurückgehalten“, die letzten 7 Tage). Ältere Monate (mehr als 85 Tage zurück) bekommen diesen Anhang nicht. Die Zahl „zurückgehalten“ beginnt mit dem Update: Der erste Bericht danach zählt sie nur für die letzten 12 Tage (ältere Entscheidungen sind dann schon gelöscht).

Zu jedem Bericht entsteht außerdem je Cluster ein eigenes PDF (Clusterseite und Anhänge dieses Clusters) und eine JSON-Datei mit allen berechneten Werten.

### Berichtsarchiv

Am unteren Rand stehen alle erstellten Berichte mit Monat, Erstellungszeit und Art (automatisch oder Zwischenbericht). **Gesamt** lädt den Gesamtbericht, die Cluster-Namen laden das jeweilige Cluster-PDF, **JSON** die Daten. Berichte liegen im `/reports`-Volume. Ein archivierter Bericht ist der eingefrorene Nachweis seines Monats und ändert sich nicht mehr, auch wenn später VMs gelöscht werden. **Löschen** entfernt einen Bericht samt aller Dateien nach einer Rückfrage.

Ändert sich das Layout des Berichts so, dass es auch das Archiv betrifft, baut Backup Sentinel das Archiv nach dem Update einmal neu auf: Berichte im alten Layout (auch Zwischenberichte) werden durch den Monatsbericht ersetzt, und für jeden abgeschlossenen Monat seit Beginn der Aufzeichnung entsteht ein Monatsbericht, ohne E-Mail. Die Aufzeichnung eines Clusters beginnt, als er in Backup Sentinel aufgenommen wurde; ältere Snapshots zeigen nur, was die Aufbewahrungsregeln übrig ließen, und werden nicht gemessen. Nachträglich erstellte Berichte rechnen mit den heutigen RPO- und Test-Einstellungen; ihr Erstellungsdatum steht in der Fußzeile.

Der Bericht des Vormonats entsteht beim ersten Sync nach dem Monatswechsel automatisch und geht, wenn E-Mail aktiv ist, als PDF an die Empfänger. Ein Zwischenbericht verhindert den automatischen Monatsbericht nicht.

---

## Benachrichtigungen

Die Benachrichtigungsseite (`/notifications`, Glocken-Symbol in der Kopfzeile) listet die Benachrichtigungen der letzten 30 Tage, neueste zuerst, 50 pro Seite.

- **Filter** -- Typ, Cluster und Kanal (Gotify / E-Mail); **Filter zurücksetzen** hebt sie auf.
- **Spalten** -- Zeit, Typ, Cluster, Nachricht und Kanal. Ein Klick auf eine Nachricht zeigt Titel und vollständigen Text.
- **CSV exportieren** -- Lädt die gefilterte Liste als `notifications.csv` herunter (Semikolon als Trennzeichen).

Aufgeführt sind nur tatsächlich zugestellte Benachrichtigungen. Einträge werden 90 Tage aufbewahrt.

---

## Einstellungen

Die Einstellungsseite (`/settings`) ist die zentrale Verwaltung für Cluster, PBS-Verbindungen und Benachrichtigungen. Sie ist in vier Tabs gegliedert: **Cluster** (Cluster, PBS-Verbindungen, neuer Cluster, Governance), **Benachrichtigungen**, **Erscheinungsbild** und **Änderungsprotokoll**. Der aktive Tab steht in der Adresse (z. B. `/settings#benachrichtigungen`), Links darauf öffnen direkt diesen Tab; die Pfeiltasten wechseln zwischen den Tabs.

### Neuen Cluster hinzufügen

1. **Clustername** eingeben (z. B. `pve-prod`).
2. **PVE-API-URL** eingeben (z. B. `https://pve.example.internal:8006`).
3. Auf **Cluster vorbereiten** klicken.
4. Ein Bootstrap-Skript wird angezeigt. Führen Sie dieses Skript auf einem beliebigen Node des Proxmox-Clusters aus, um einen API-Token zu erstellen und den Cluster automatisch zu registrieren.
5. Die Seite wartet auf den Abschluss -- sobald das Skript fertig ist, erscheint der Cluster in der Liste.

### Cluster verwalten

Jeder registrierte Cluster wird als Karte angezeigt mit:

- **Sync-Button** -- Löst eine sofortige Synchronisation aus.
- **Clustername-Link** -- Navigiert zur Cluster-Detailseite.
- **Umbenennen-Button** -- Ändert den Anzeigenamen.
- **Löschen-Button** -- Entfernt den Cluster und alle zugehörigen Daten.
- **PVE-URL** -- Der konfigurierte API-Endpunkt, davor das PVE-Sync-Symbol (Farben wie auf der Übersicht, Tooltip mit dem letzten Sync, Klick öffnet das Log).

### PBS-Verbindungen

Jede Cluster-Karte hat einen Button **PBS hinzufügen**, um einen Proxmox Backup Server anzubinden:

1. Auf **PBS hinzufügen** klicken. Ein Bootstrap-Befehl wird angezeigt; einzugeben ist nichts, PBS-Name und API-URL ermittelt das Skript selbst.
2. Den Befehl kopieren und auf dem PBS-Host als root ausführen.
3. Die Seite wartet auf den Abschluss. Nach der Verbindung erscheint der PBS unter dem Cluster mit eigenem Sync-Symbol (Klick öffnet sein Log).

Über den PBS steht **NIS2-Nachweis ab**: der erste Monat, den der NIS2-Bericht für diesen Cluster misst. Das braucht es, wenn die VMs erst später eingezogen sind und ältere Snapshots mitgebracht haben – sonst zählten sie für Monate, in denen der Cluster noch leer war. Leer = ab Aufnahme in Backup Sentinel. Davor erscheint der Cluster in keinem Bericht, und Monate ohne gemessene VM bekommen gar keinen Bericht. Eine Änderung erstellt die Monatsberichte im Archiv sofort im Hintergrund neu (ohne E-Mail); Zwischenberichte bleiben.

Jeder angebundene PBS hat zwei Felder:

- **Namespace** -- Beschränkt die Verbindung auf diesen Namespace samt Unter-Namespaces, z. B. das Ziel eines Pull-Syncs mit den Kopien dieses Clusters. Leer = nur Root-Namespace.
- **Aliase** -- Weitere Hostnamen oder IPs, unter denen PVE oder ein Sync-Remote diesen PBS kennt (durch Komma getrennt). Nur nötig, wenn Backup Sentinel den PBS nicht selbst erkennt, z. B. in einem getrennten Backup-Netz.

PBS-Verbindungen können einzeln entfernt werden.

### Benachrichtigungs-Einstellungen

Der Tab **Benachrichtigungen** konfiguriert die Benachrichtigungskanäle:

**Gotify (Push-Benachrichtigungen):**
- Gotify-Server-URL.
- API-Token (verschlüsselt gespeichert).
- Aktivieren/Deaktivieren-Schalter.
- Test-Button zur Verbindungsprüfung.

**E-Mail (SMTP):**
- SMTP-Host, Port, TLS-Modus (SSL/STARTTLS/ohne).
- Benutzername und Passwort (verschlüsselt gespeichert).
- Absenderadresse und Empfängerliste.
- Aktivieren/Deaktivieren-Schalter.
- Test-Button zum Senden einer Test-E-Mail.

**Ruhezeiten (Quiet Hours):**
- Ruhezeiten aktivieren/deaktivieren.
- Start- und Endzeit (z. B. 22:00 -- 07:00).
- Während der Ruhezeiten werden Gotify-Meldungen zurückgehalten und nach dem Ende der Ruhezeit gesammelt verschickt. E-Mails sind nicht betroffen.

**Benachrichtigungstypen** -- Gotify meldet:

| Typ | Wann | Priorität |
|-----|------|-----------|
| Backup kritisch | Das Backup einer VM ist kritisch alt oder fehlt | 8 |
| Größenanomalie | Ein Backup ist deutlich größer oder kleiner als der Durchschnitt der VM | 5 |
| Sync fehlgeschlagen | Ein Cluster-Sync ist fehlgeschlagen | 7 |
| Sync überfällig | Seit 24 Stunden kein erfolgreicher Sync (einmal pro Ausfall; **auch per E-Mail**) | 9 |
| Restore überfällig | Ein Restore-Test ist überfällig (nur wenn eingeschaltet, siehe unten) | 6 |
| Backup langsam | Ein laufendes Backup dauert deutlich länger als üblich (einmal pro Lauf) | 5 |
| Datastore fast voll | Ein PBS-Datastore läuft voll | 8 |
| Verify fehlgeschlagen | Ein PBS-Verify eines Backups ist fehlgeschlagen (einmal pro Snapshot) | 8 |
| Unverschlüsselt | Ein Cluster hat unverschlüsselte Backups | 6 |

Dieselbe Meldung geht höchstens einmal in 24 Stunden hinaus. Gotify-Meldungen werden 5 Minuten gesammelt; kommt nichts Neues dazu, gehen sie als eine Nachricht („Backup Sentinel: N Meldungen“) mit der höchsten enthaltenen Priorität hinaus. E-Mail wird nur für Sync-Ausfälle über 24 Stunden, den monatlichen PDF-Bericht und den Wochenbericht genutzt.

**Überfällige Restore-Tests** -- Im Gotify-Block lässt sich *Warnung bei überfälligen Restore-Tests senden* einschalten (Standard: aus). Dann meldet jeder Sync VMs, deren letzter Restore-Test älter als ihr Intervall ist, einmal pro VM und Tag mit der Zahl der überfälligen Tage. Nie getestete VMs („offen“) lösen keine Warnung aus.

**Wochenbericht** -- Ist E-Mail aktiv und der Schalter *Wochenbericht* gesetzt (Standard), kommt jeden Montag ab 7 Uhr eine gestaltete HTML-Mail (mit Textversion für Mail-Programme ohne HTML): im Kopf Logo und Schriftzug wie in der Web-Oberfläche, oben das Urteil der Woche („Alles im grünen Bereich“ oder „N Punkte brauchen Aufmerksamkeit“), die Kennzahlen und je Cluster eine Zeile mit VMs, Nodes, Verschlüsselung und dem, was Aufmerksamkeit braucht (kritisch, Warnungen, fehlgeschlagene Backups, fällige Restore-Tests, Sync-Fehler), darunter die Probleme -- Backups, Verifies, fast volle Datastores (mit Füllstand) -- und als Info die Voll-Läufe der Woche und VMs mit nur einem Backup-Standort, zum Schluss der Stand der Restore-Tests. VM-Namen verlinken auf ihren Cluster (dafür muss `APP_URL` gesetzt sein). Der Button **Wochenbericht-Vorschau** zeigt den Bericht so, wie er jetzt verschickt würde. War der Server montags aus, wird der Bericht im Lauf der Woche nachgeholt.

### Erscheinungsbild

Der Tab **Erscheinungsbild** legt die Farben der Oberfläche fest:

- **Vorlage:** *Neutral* (Standard).
- **Vier Grundfarben:** Primärfarbe, Akzent (Hauptaktion), Hintergrund und laufende Backups. Alle übrigen Töne, auch der Dark Mode, werden daraus berechnet. Eine Vorschau zeigt die Wirkung vor dem Speichern.
- **Kontrastprüfung:** Beim Speichern wird nach WCAG geprüft (Text ≥ 4,5:1, laufende Backups ≥ 3:1). Bei schlechter Lesbarkeit erscheint eine Warnung mit dem gemessenen Wert; gespeichert wird trotzdem.
- **Eigenes CSS** für alles, was die Grundfarben nicht abdecken (z. B. Dark-Mode-Töne); gilt nicht für den PDF-Bericht.
- **Auf Vorlage zurücksetzen** entfernt die eigenen Farben; das eigene CSS bleibt.

Änderungen landen im Einstellungs-Audit. Der PDF-Report übernimmt Primär-, Akzent- und Laufend-Farbe.

### Governance-Panel

Ein Seitenbereich fasst die NIST-CSF-2.0-Ausrichtung zusammen:

- **Identify** -- Asset-Inventar über PVE/PBS-Sync.
- **Protect** -- Verschlüsselungs-Monitoring, Backup-Policy-Durchsetzung.
- **Detect** -- Automatische Alarmierung bei Fehlern und Anomalien.
- **Recover** -- Dokumentierte Restore-Tests mit Compliance-Tracking.

### Einstellungs-Auditlog

Änderungen an Einstellungen werden mit Zeitstempel und dem ändernden Benutzer protokolliert (abgeleitet aus den OAuth2-Proxy-Headern), ebenso das Anlegen und Löschen von Clustern und PBS, manuell eingetragene Restore-Tests sowie jedes Erzeugen und Löschen eines Berichts samt dessen SHA-256-Prüfsumme.

Das Protokoll lässt sich nur fortschreiben: Die Datenbank lehnt Ändern und Löschen ab, und jeder Eintrag trägt eine Prüfsumme über sich und seinen Vorgänger. Über der Tabelle steht, ob die Kette stimmt – oder ab welchem Eintrag nicht mehr.

Archivierte Berichte tragen ebenfalls eine SHA-256-Prüfsumme (Tooltip auf dem Erstellungsdatum). Weicht eine Datei später davon ab, zeigt das Archiv ein ⚠ und der Download wird verweigert. Löschen dürfen nur Admins.

---

## Design & Sprache

### Design umschalten

Backup Sentinel unterstützt drei Design-Modi. Der Umschalter in der Kopfzeile wechselt reihum:

- **Hell** -- Heller Hintergrund mit dunklem Text.
- **Dunkel** -- Dunkler Hintergrund mit hellem Text.
- **Automatisch** -- Folgt der Betriebssystem-Einstellung (`prefers-color-scheme`).

Die Auswahl wird im lokalen Speicher des Browsers (`bsentinel-theme`) abgelegt und bleibt sitzungsübergreifend erhalten. Sie gilt nur für diesen Browser.

### Sprache umschalten

Die Anwendung ist vollständig zweisprachig (Deutsch und Englisch). Der Sprach-Button in der Kopfzeile (DE / EN) wechselt sie. Die Auswahl wird je Browser im Cookie `bsentinel-lang` gespeichert und gilt für alle Beschriftungen der Oberfläche.

Alles, was auf dem Server entsteht -- PDF-Berichte, Gotify- und E-Mail-Benachrichtigungen, der Wochenbericht und Sync-Logs --, verwendet die vom Administrator eingestellte Serversprache (`BSENTINEL_REPORT_LANGUAGE`, Standard Deutsch), unabhängig von der Sprache der Oberfläche.


## Automatisierte Restore-Tests

Unter **Einstellungen → Restore-Server** wird der dedizierte PVE-Restore-Host einmalig hinterlegt. Danach aktivierst du den Test **pro VM** (im VM-Einstellungs-Panel der Cluster-Seite): Turnus wählen (Monat/Quartal/Halbjahr/Jahr, Default Halbjahr), optional TCP-Ports (z. B. 3389, 445) und ob bei Fehlschlag angehalten werden soll. **Jetzt testen** reiht sofort einen Lauf ein.

Die Seite **Restore-Tests** (`/restore`) zeigt laufende Läufe mit Prozent und voraussichtlichem Ende („bis 16:20“, wie bei den Backup-Kacheln; an einem anderen Tag mit Datum). Die Disk-Leiste darunter füllt sich Disk für Disk mit dem kopierten Anteil; die Disk, die gerade zurückgesichert wird, pulsiert an ihrer Kante. Außerdem zeigt sie die Host-Kapazität und — nach einem Fehlschlag mit „Anhalten" — die gehaltenen Umgebungen. Dort kannst du nach einer Anpassung **erneut testen**, bei Erfolg **als erfolgreich dokumentieren** (räumt ab) oder **abräumen**. Die Queue lässt sich manuell anhalten/fortsetzen.

Das funktioniert für **VMs und LXC-Container** gleich — für einen Container trägst du einfach dessen Dienst-Port als TCP-Port ein (z. B. `5403` für ein Corosync-Qdevice), und der Test prüft nach dem Restore, dass der Container bootet und auf dem Port antwortet.

**Restore-Tests und der Ablauf.** Steht der Datastore, von dem ein geplanter Test liest, im Ablauf auf *aktiv*, wartet der Test, bis dort keine Garbage Collection läuft und – auf einem langsamen Datastore – nichts anderes Schweres, und startet nie während einer PBS-Wartung, eines Stopps oder einer Pause. Warum er wartet, steht auf der Restore-Seite unter dem Lauf und im Lauf-Kasten des Clusters (Spur *Restore-Tests*). Im Dry-Run wird das nur notiert; manuell gestartete Tests warten nie. Einzelheiten: Admin-Handbuch, *Restore-Tests und der Ablauf*.
