# Pixelpings – Bilder, Text und Farbflächen

Zeichnet ein Bild (`--image`), Text (`--text`) oder ein Rechteck (`--color --width --height`) per ICMPv6-Echo auf die Pixelpings-Leinwand.

## Inhalt

- `pixelpings.py`: Kommandozeile, Bild-/Textrendering und Sender.
- `pixelpings_monitor.py`: Leinwand-Snapshot und Live-Farbabgleich.
- `pixelpings_queue.py`: Dauerhafte Sender mit einer Reparatur-Warteschlange.
- `pixelpings_multi.py`: Mehrere unabhängige Python-Prozesse.
- `fonts/DejaVuSans.ttf` und `fonts/LICENSE-DejaVu.txt`: Textschrift samt Lizenz.
- `requirements.txt`: Python-Abhängigkeit Pillow.
- `test_pixelpings_queue.py`, `test_pixelpings_multi.py`: Offline-Tests mit simulierten Sockets.

Alle Module und der Ordner `fonts` müssen im selben Verzeichnis liegen.

## Voraussetzungen und Installation

Linux mit IPv6, Python 3.10+ und Pillow. Zum Senden werden Raw-Socket-Rechte (root/CAP_NET_RAW) benötigt; Planung und Bildaufbereitung funktionieren ohne.

`--source-prefix` ist Pflicht und muss ein eigenes oder ausdrücklich freigegebenes, korrekt geroutetes IPv6-Netz sein. Das Skript richtet keine Adressen, Routen oder Firewallregeln ein. Für Echo-Antworten muss auch der Rückweg zum Host funktionieren.

Unter Debian/Ubuntu beispielsweise:

```bash
sudo apt-get install python3 python3-venv
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

## Beispiele: erst planen, dann senden

`DEIN_NETZ/48` durch ein eigenes, geroutetes IPv6-Präfix ersetzen. Ohne `--send` wird nichts gezeichnet und kein Leinwand-Stream geöffnet.

Bild mit 300 Pixel Breite, proportional skaliert:

```bash
.venv/bin/python pixelpings.py \
  --image bild.png --width 300 --x 20 --y 20 \
  --source-prefix 'DEIN_NETZ/48' --rate 500 --workers 5 \
  --benchmark --loop
```

Text mit 12-Pixel-Schrift und weißem Hintergrund:

```bash
.venv/bin/python pixelpings.py \
  --text 'Hallo Welt' --font-size 12 --color 000000 \
  --background ffffff --margin 5 --x 20 --y 20 \
  --source-prefix 'DEIN_NETZ/48' --rate 500 --workers 5 \
  --benchmark --loop
```

Einfarbiges Rechteck:

```bash
.venv/bin/python pixelpings.py \
  --color ffffff --width 300 --height 20 --x 20 --y 20 \
  --source-prefix 'DEIN_NETZ/48' --rate 500 --workers 5 \
  --benchmark --loop
```

Zum Zeichnen mit `sudo` und `--send` ausführen, z. B. ein Bild mit zwei Prozessen:

```bash
sudo .venv/bin/python pixelpings.py \
  --image bild.png --width 300 \
  --x 20 --y 20 \
  --source-prefix 'DEIN_NETZ/48' \
  --rate 500 --workers 8 --processes 2 \
  --benchmark --loop --send
```
`Strg+C` stoppt die gesamte Prozessgruppe. Bereits gezeichnete Pixel bleiben auf der Leinwand.

## Parameter

Die vollständige Liste liefert `python3 pixelpings.py --help`.

| Parameter | Bedeutung |
| --- | --- |
| `--image FILE` | PNG oder JPEG. EXIF-Ausrichtung wird berücksichtigt. |
| `--text TEXT` | Statt einer Bilddatei Text zeichnen; Standardfarbe Schwarz. |
| `--font-size N` | Textschriftgröße in Pixeln, Standard 12. Sichtbare Zeichenhöhe kann kleiner sein. |
| `--color RRGGBB` | Bei Bild/Text Vordergrundfarbe ersetzen. Ohne Bild/Text einfarbiges Rechteck. |
| `--width N` | Proportionale Bildbreite oder Rechteckbreite. |
| `--height N` | Nur Rechteckhöhe, keine Bildverzerrung. |
| `--background RRGGBB` | Transparenz mit Hintergrundfarbe verrechnen. Ohne Option wird Alpha unter 128 übersprungen. |
| `--margin N` | Außenrand in Hintergrundfarbe. Erfordert `--background`. |
| `--x X --y Y` | Pflicht. Motivposition, ohne Rand. |
| `--source-prefix NETZ1,NETZ2` | Pflicht. Ein oder mehrere eigene Quellnetze. |
| `--rate N` / `--pps N` | Gesamtrate 1..50000, Standard 90. Keine garantierte tatsächliche Rate. |
| `--workers N` | 1..256 Sender-Threads insgesamt, Standard 8. |
| `--processes N` | 1..32 Python-Prozesse, Standard 1. Mehrprozessmodus erfordert unbegrenzten Queue-Loop. |
| `--benchmark` | Live-Leinwandmonitor und standardmäßig nur abweichende Pixel senden. |
| `--only-missing` | Farbvergleich aktivieren, einschließlich Monitor. |
| `--repaint-all` | Mit Benchmark trotzdem alle Pixel senden; kein Mehrprozess-Queue-Modus. |
| `--loop` | Dauerbetrieb; bei Farbvergleich ohne `--rounds` kontinuierliche Queue. |
| `--retry-delay N` | Noch falsche Pixel nach mindestens N Sekunden erneut einreihen, Standard 2. |
| `--rounds N` | Begrenzter Rundenmodus; mit `--processes > 1` nicht kombinierbar. |
| `--wait N` | Echo-Wartezeit im Rundenmodus; kein globaler Stopp im Queue-Modus. |
| `--limit N` | Nur die ersten N vorbereiteten Pixel berücksichtigen. |
| `--prefix NETZ` | Ziel-/64. Default ist das öffentliche Pixelpings-Ziel; Benchmark unterstützt nur dieses Ziel. |
| `--report FILE` | JSON-Status speichern. |
| `--send` | Tatsächlich senden; ohne diesen Schalter nur Planung. |

Das Motiv inklusive Rand muss auf 1920 × 1080 passen. Bei 5 Pixel Rand müssen x/y mindestens 5 sein. `--color` bei einem Bild ersetzt dessen ursprüngliche Farben. JPEG hat keine Transparenz.

## Quellnetze, Queue und Prozesse

Die Quellnetze werden auf IPv6-Format und verfügbare /64 geprüft; es gibt keine feste Netzliste. Doppelte Netze werden zusammengefasst, überlappende abgewiesen. Die festen /64 werden möglichst gleichmäßig über die Netze verteilt und bleiben während des Laufs erhalten. Normalerweise wird ein /64 je angefangene 100 Pings/s gewählt, mindestens eines je Netz. Jede Quelle ist auf maximal 100 Pings/s begrenzt, zusätzlich gilt das globale Budget.

Die Queue überspringt passende Pixel und reiht Änderungen erneut ein. Bei ausgefallenem oder veraltetem Monitor wird gestoppt. `TX pps`, Echo-Antworten und bestätigte Farbänderungen sind unterschiedliche Messgrößen. Eine Echo-Antwort beweist keine Pixelannahme; der Live-Monitor ist ebenfalls keine exakte Paketannahmequote.

Beispiel für mehrere Kerne: `--rate 16000 --workers 32 --processes 4` verteilt das Budget auf vier unabhängige Prozesse. Pixel und /64 sind innerhalb dieses Aufrufs disjunkt. Jeder Prozess hat einen eigenen Live-Stream. Freie Rate einer bereits passenden Pixelpartition wird nicht dynamisch an andere Prozesse übertragen. Unabhängig gestartete Skriptinstanzen teilen ihre Limiter nicht.

Bei hohem Verkehrsvolumen muss der Host auch ausreichend mit wechselnden Zieladressen umgehen können. Insbesondere eine volle Conntrack-Tabelle kann lokale Paketverluste verursachen. Dieses Paket ändert keine Kernel-, Conntrack- oder Firewallkonfiguration automatisch.

## Offline-Tests

```bash
.venv/bin/python test_pixelpings_queue.py
.venv/bin/python test_pixelpings_multi.py
```

Die Tests verwenden simulierte Sockets. Der Mehrprozesstest startet echte lokale Prozesse und Threads, sendet aber keine Netzwerkpakete.
