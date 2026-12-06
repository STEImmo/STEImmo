# STEImmo

STEImmo ist eine Webanwendung für die Verwaltung und Suche studentischer Wohnungen. Interessierte können Wohnungen finden und sich bewerben. Die Immobilienverwaltung bearbeitet Bewerbungen, verwaltet den Bestand und dokumentiert Wohnungsübergaben.

Die Anwendung ist ein Django-Monolith mit Python 3.13, Django 5.2 LTS, serverseitigen Templates und UIkit. PostgreSQL 18.6 speichert die Anwendungsdaten. Docker Compose betreibt die Dienste, in Produktion läuft Django mit Gunicorn hinter Caddy.

## Deployment

Die Einrichtung von Django, Server, Proxy und GitHub Actions steht in der [Deployment-Anleitung](DEPLOY.md).

## Weiterführende Dokumentation

- [Projektregeln für Coding-Agents](AGENTS.md)
- [Architekturentscheidungen](docs/decisions/)
- [Anforderungen an fachliche Einstellungen](docs/admin-settings-user-stories.md)
