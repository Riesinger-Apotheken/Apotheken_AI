from __future__ import annotations

import pytest

from apotheken_ai.clients.nextcloud import NextcloudClient
from apotheken_ai.config import Settings


def test_staff_client_blocks_payroll_hr_and_readonly_writes() -> None:
    cfg = Settings(
        nextcloud_user="ai-brain",
        nextcloud_password="pw",
        nextcloud_hr_user="ai-hr-brain",
        nextcloud_hr_password="hrpw",
    )
    nc = NextcloudClient(cfg, allow_verwaltung=False)
    assert nc.user == "ai-brain"

    for forbidden in ("Apothekenverwaltung/Personal/Gehalt.txt", "Martinus/Intern", "Cosmas/Bilanzen", "KI-Verwaltung/00_Personal-Inbox"):
        with pytest.raises(PermissionError):
            nc._normalize_rel(forbidden)

    with pytest.raises(PermissionError):
        nc._normalize_rel("KI-Workspace/../Apothekenverwaltung/secret")

    # Read-only folders must reject writes
    for ro_path in ("QMS_Fortbildungen/QMS-Formulare/test.docx", "Marketing/Logos/test.png", "Bestellungen/a.pdf"):
        norm = nc._normalize_rel(ro_path)
        with pytest.raises(PermissionError):
            nc._assert_writable(norm)

    # Staff writable folders + Collectives wiki are permitted
    for rw_path in (
        "KI-Workspace/01_KI-Review-Staging/SOP-Entwuerfe/test.md",
        ".Collectives/Riesinger-Handbuch/HV-und-Beratung/test.md",
        "Riesinger-Handbuch/test.md",
    ):
        norm = nc._normalize_rel(rw_path)
        nc._assert_writable(norm)


def test_hr_client_uses_dedicated_account_and_is_confined_to_ki_verwaltung() -> None:
    cfg = Settings(
        nextcloud_user="ai-brain",
        nextcloud_password="pw",
        nextcloud_hr_user="ai-hr-brain",
        nextcloud_hr_password="hrpw",
    )
    nc_hr = NextcloudClient(cfg, allow_verwaltung=True)
    assert nc_hr.user == "ai-hr-brain"

    # Allowed strictly under KI-Verwaltung
    norm = nc_hr._normalize_rel("KI-Verwaltung/01_Arbeitsvertraege-Entwuerfe/test.docx")
    nc_hr._assert_writable(norm)

    # Blocked from payroll, branch folders, and staff workspace
    for forbidden in (
        "Apothekenverwaltung/Personal/Mareike Berger",
        "KI-Workspace/01_KI-Review-Staging/test.md",
        "QMS_Fortbildungen/QMS-Formulare/test.docx",
        "Marketing/Logos/RiesingerR.png",
    ):
        with pytest.raises(PermissionError):
            nc_hr._normalize_rel(forbidden)
