from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

import httpx
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

DEFAULT_BASE_URL = os.getenv("ORCHESTRATOR_URL", "http://10.0.30.10:8088")
API_KEY = os.getenv("ORCHESTRATOR_API_KEY", "")


def _headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {API_KEY}"} if API_KEY else {}


def _wait_job(client: httpx.Client, base_url: str, job_id: str, timeout_s: int = 600) -> dict:
    deadline = time.time() + timeout_s
    last_len = 0
    while time.time() < deadline:
        r = client.get(f"{base_url}/api/jobs/{job_id}", headers=_headers(), timeout=30.0)
        r.raise_for_status()
        data = r.json()
        logs = data.get("logs", [])
        for line in logs[last_len:]:
            print(line)
        last_len = len(logs)
        if data["status"] in ("completed", "failed"):
            return data
        time.sleep(3)
    raise TimeoutError(f"Job {job_id} timed out after {timeout_s}s")


def main() -> int:
    parser = argparse.ArgumentParser(description="Riesinger Apotheken AI Control CLI")
    parser.add_argument("--url", default=DEFAULT_BASE_URL, help="Orchestrator base URL")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Check orchestrator, Lemonade, Nextcloud, and Qdrant health")
    sub.add_parser("bootstrap", help="Create Master PPTX template and onboarding skeleton")
    sub.add_parser("ingest-initial", help="Index QMS_Fortbildungen, pDL_Informationen, Bestellungen")

    p_pres = sub.add_parser("make-presentation", help="Run unattended research + PPTX generation")
    p_pres.add_argument("--topic", required=True)
    p_pres.add_argument("--audience", default="Apotheker, PTA & PKA")
    p_pres.add_argument("--slides", type=int, default=8)
    p_pres.add_argument("--notes", default="")
    p_pres.add_argument("--wait", action="store_true")

    p_scribe = sub.add_parser("scribe", help="Convert Nextcloud doc or text into 3-Speed SOP")
    p_scribe.add_argument("--path", default="")
    p_scribe.add_argument("--text", default="")
    p_scribe.add_argument("--title", default="")
    p_scribe.add_argument("--category", default="hv")
    p_scribe.add_argument("--wait", action="store_true")

    p_admin = sub.add_parser("admin-doc", help="Generate administrative .docx into Staging")
    p_admin.add_argument("--type", default="retax_einspruch")
    p_admin.add_argument("--title", default="")
    p_admin.add_argument("--instructions", required=True)
    p_admin.add_argument("--ref", default="")
    p_admin.add_argument("--wait", action="store_true")

    p_agent = sub.add_parser("create-agent", help="Register a new field specialist agent")
    p_agent.add_argument("--id", required=True)
    p_agent.add_argument("--name", required=True)
    p_agent.add_argument("--field", required=True)
    p_agent.add_argument("--description", default="")
    p_agent.add_argument("--privacy", choices=["local_only", "public_ok"], default="local_only")
    p_agent.add_argument("--prompt", default="")

    p_chat = sub.add_parser("chat", help="Ask a registered agent a question")
    p_chat.add_argument("--agent", default="onboarding_buddy")
    p_chat.add_argument("--message", required=True)
    p_chat.add_argument("--roles", default="Mitarbeiter,PTA")

    args = parser.parse_args()
    base = args.url.rstrip("/")

    with httpx.Client(timeout=600.0) as client:
        if args.cmd == "status":
            r = client.get(f"{base}/health")
            print(json.dumps(r.json(), indent=2, ensure_ascii=False))
            return 0 if r.status_code == 200 else 1

        if args.cmd == "bootstrap":
            r = client.post(f"{base}/api/bootstrap", headers=_headers())
            r.raise_for_status()
            print(json.dumps(r.json(), indent=2, ensure_ascii=False))
            return 0

        if args.cmd == "ingest-initial":
            targets = [
                ("QMS_Fortbildungen/QMS-Formulare", ["Mitarbeiter", "Apotheker", "PTA", "PKA"], "qms"),
                ("Riesinger-Apotheken/pDL_Informationen", ["Mitarbeiter", "Apotheker", "PTA"], "pdl"),
                ("Bestellungen", ["Mitarbeiter", "PKA", "PTA"], "einkauf"),
                ("KI-Workspace/10_Riesinger-Handbuch", ["Mitarbeiter", "Apotheker", "PTA", "PKA"], "handbuch"),
            ]
            for nc_path, roles, domain in targets:
                print(f"Indexing {nc_path} ({domain})...")
                r = client.post(
                    f"{base}/api/rag/ingest",
                    headers=_headers(),
                    json={"nc_path": nc_path, "roles": roles, "domain": domain},
                )
                r.raise_for_status()
                print(json.dumps(r.json(), indent=2, ensure_ascii=False))
            return 0

        if args.cmd == "make-presentation":
            r = client.post(
                f"{base}/api/jobs/presentation",
                headers=_headers(),
                json={
                    "topic": args.topic,
                    "audience": args.audience,
                    "slide_count": args.slides,
                    "extra_notes": args.notes,
                },
            )
            r.raise_for_status()
            data = r.json()
            print(json.dumps(data, indent=2))
            if args.wait:
                final = _wait_job(client, base, data["job_id"])
                print(json.dumps(final, indent=2, ensure_ascii=False))
            return 0

        if args.cmd == "scribe":
            r = client.post(
                f"{base}/api/jobs/scribe",
                headers=_headers(),
                json={
                    "nc_source_path": args.path,
                    "raw_text": args.text,
                    "title_hint": args.title,
                    "category": args.category,
                },
            )
            r.raise_for_status()
            data = r.json()
            print(json.dumps(data, indent=2))
            if args.wait:
                final = _wait_job(client, base, data["job_id"])
                print(json.dumps(final, indent=2, ensure_ascii=False))
            return 0

        if args.cmd == "admin-doc":
            r = client.post(
                f"{base}/api/jobs/admin-doc",
                headers=_headers(),
                json={
                    "doc_type": args.type,
                    "title_hint": args.title,
                    "instructions": args.instructions,
                    "reference_nc_path": args.ref,
                },
            )
            r.raise_for_status()
            data = r.json()
            print(json.dumps(data, indent=2))
            if args.wait:
                final = _wait_job(client, base, data["job_id"])
                print(json.dumps(final, indent=2, ensure_ascii=False))
            return 0

        if args.cmd == "create-agent":
            sys_prompt = args.prompt or (
                f"Du bist {args.name}, Fachspezialist für {args.field} in den Riesinger Apotheken. "
                f"Antworte praxisnah auf Deutsch und verweise auf verifizierte Nextcloud-Dokumente."
            )
            r = client.post(
                f"{base}/api/agents/register",
                headers=_headers(),
                json={
                    "id": args.id,
                    "name": args.name,
                    "field": args.field,
                    "description": args.description or f"Spezialisierter Assistent für {args.field}",
                    "privacy": args.privacy,
                    "prefer_frontier": args.privacy == "public_ok",
                    "allowed_roles": ["Mitarbeiter", "Apotheker", "PTA", "PKA"],
                    "mcp_tools": ["mcp-brain-rag", "mcp-nextcloud"],
                    "system_prompt": sys_prompt,
                },
            )
            r.raise_for_status()
            print(json.dumps(r.json(), indent=2, ensure_ascii=False))
            return 0

        if args.cmd == "chat":
            r = client.post(
                f"{base}/api/chat",
                headers=_headers(),
                json={
                    "agent_id": args.agent,
                    "message": args.message,
                    "user_roles": [x.strip() for x in args.roles.split(",") if x.strip()],
                },
            )
            r.raise_for_status()
            print(json.dumps(r.json(), indent=2, ensure_ascii=False))
            return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
