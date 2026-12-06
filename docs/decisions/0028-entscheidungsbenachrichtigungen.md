# 0028 Entscheidungs- und Abschlussbenachrichtigungen

Optionale Hinweise für #202 greifen bestehende fachliche Übergänge und die
Versandentscheidung aus #205 auf. Die Annahme und der ausdrückliche Vertragsversand
sind getrennte Aktionen. Sobald der Vertragsversand protokolliert wurde, wird eine
noch wartende Annahmemail unterdrückt. Die Vertragsmail nennt die Annahme und den
nächsten Schritt. Rückzüge informieren aktive Konten mit Mitarbeiterzugriff, weil
der vorhandene Bewerbungsablauf keine personenbezogene Bearbeitungszuordnung hat.
Terminbezogene offene Schritte werden über die bestehende Absage beendet. Künftige
Erinnerungsläufe aus #203 berücksichtigen den aktuellen fachlichen Zustand.

Die Versandabsicht wird innerhalb der fachlichen Transaktion pro Ereignisversion
und Konto eindeutig gespeichert. Nach dem Commit sowie bei
`python manage.py send_decision_notifications` wird der Anlass einschließlich
Empfängerberechtigung, Dokumentverfügbarkeit und aktueller Präferenzen geprüft.
Eine Abwahl unterdrückt bereits vorgemerkte Meldungen zusammen mit dem Speichern
der Einstellungen dauerhaft. Nach der HTML-Erstellung wird der Anlass mit dem
aktuellen Konto erneut unmittelbar vor der SMTP-Übergabe geprüft. Für
Bewerbungsmails koordinieren #201 und #202 die Übergabe mit derselben
Bewerbungssperre, auch beim ausdrücklichen Vertragsversand.
Der Befehl kann durch den betrieblichen Zeitgeber aus #194 aufgerufen werden.
HTTP-Auslöser verwenden den geprüften Request-Host. Für modellseitige Auslöser ohne
HTTP-Request muss `DJANGO_DECISION_NOTIFICATION_ORIGIN` die öffentliche HTTPS-Adresse
des Projekts enthalten.

Maximal drei Zustellversuche sind bei einer vorübergehenden SMTP-Ablehnung oder
einer verweigerten Verbindung zulässig. Bei unklarem Transportergebnis oder
Prozessabbruch nach Beginn des Versands prüft der Betrieb den Versandstatus vor
einer erneuten Zustellung. Demo- und Vorschau-Mailbackends unterdrücken Hinweise.
Die Protokollmail prüft dieselbe archivierte PDF-Datei samt Prüfsumme wie der Download.
Der Vermietungsabschluss löst nach Kontozuordnung und Vertragsablage eine
einmalige Nachricht mit dem geschützten Link zum Mietvertrag aus.

Die Verwaltung erfasst einen tatsächlich erhaltenen Vertrag über eine eigene Aktion
in der angenommenen Bewerbung. Das Ereignis hält Konto und Zeitpunkt fest. Es löst
pro berechtigtem Verwaltungskonto einen Hinweis mit Link zur Bewerbung aus.
Ein späterer Vermietungsabschluss unterdrückt noch offene Hinweise zum Rücklauf.

## Mailformat und Vorgangskontext

Die Nachrichten werden als Klartext mit ausgeschriebenen Links gesendet. Der
beauftragte Vertragsversand verwendet weiterhin einen PDF-Anhang. Hinweise an
die Verwaltung nennen Bewerber und Wohnung sowie den nächsten Schritt. Die
Verwaltungszusammenfassung nennt pro Vorgang die Wohnung. Interne
Bewertungen und Nachweise bleiben im geschützten Vorgang. Eine Terminverschiebung
wird im Betreff gekennzeichnet.

Beim Vermietungsabschluss werden alle übrigen offenen Bewerbungen für dieselbe
Wohnung in derselben Transaktion abgelehnt und ihre offenen Besichtigungen beendet.
Die Absagemail nennt die anderweitige Vermietung und verlinkt den eigenen Vorgang.
Sie nutzt die bestehende Freigabe und persönliche Auswahl für Entscheidungsmails.
Der Abschluss selbst ist die auslösende Verwaltungsaktion.
