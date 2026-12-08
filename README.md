# Riesinger Apotheken AI Ecosystem

Skalierbare Multi-Agenten- und MCP-Infrastruktur für die Riesinger Apotheken (Nextcloud als Wissensgedächtnis + lokales `Qwen3.8-27B` auf `pve-intern` + optionales Google Gemini).

## Architektur & VM-Aufteilung

- **`pve-intern` (`10.0.20.10`):** Nextcloud AIO (`https://nextcloud.apo-riesinger.de`) & Lemonade Server (`:13305`) mit `Qwen3.8-27B-GGUF-Q4_K_M`, `nomic-embed-text-v2-moe-GGUF`, `bge-reranker-v2-m3-GGUF` und `Whisper-Large-v3-Turbo`.
- **`pve-agent` (`10.0.30.10`):** User-Space AI Orchestrator (`:8088`), Qdrant Vector DB (`127.0.0.1:6333`), und 4 Streamable-HTTP MCP-Server (`/mcp/nextcloud`, `/mcp/brain-rag`, `/mcp/presentations`, `/mcp/admin-docs`).
- **`pve-extern` (`10.0.10.10`):** Caddy Reverse Proxy & öffentliche Website.

## Datenschutz & Nextcloud-Grenzen

- Der dedizierte Service-User `ai-brain` (Gruppe `KI-Agenten`) hat **keinen Zugriff** auf `Apothekenverwaltung` (Lohn/Personal) und die Filial-Ordner (`GF 2–6`).
- Bestehende Wissensordner (`Marketing`, `Riesinger-Apotheken`, `QMS_Fortbildungen`, `Bestellungen`) sind für `ai-brain` **strikt read-only**.
- Schreibzugriffe sind sowohl in Nextcloud als auch im Code (`NextcloudClient`) ausschließlich auf `KI-Workspace/` und `Riesinger-Handbuch/` beschränkt.
- Agenten mit `privacy: local_only` routen ausschließlich an den lokalen Lemonade Server.

## Steuerung (CLI)

```bash
uv run python scripts/agy_ctl.py status
uv run python scripts/agy_ctl.py bootstrap
uv run python scripts/agy_ctl.py ingest-initial
uv run python scripts/agy_ctl.py make-presentation --topic "Thema" --slides 8 --wait
uv run python scripts/agy_ctl.py scribe --path "QMS_Fortbildungen/QMS-Formulare/PHM-Vorgehensweise.odt" --wait
uv run python scripts/agy_ctl.py admin-doc --type retax_einspruch --instructions "..." --wait
uv run python scripts/agy_ctl.py create-agent --id dermokosmetik --name "Dermokosmetik-Coach" --field "Dermokosmetik"
```

## Google Gemini API-Key aktivieren

In `.env` (lokal & auf `pve-agent:/home/ubuntu/apotheken-ai/.env`) `GEMINI_API_KEY=...` eintragen und auf `pve-agent` neu starten:

```bash
ssh pve-agent "/home/ubuntu/apotheken-ai/scripts/service_ctl.sh restart"
```
