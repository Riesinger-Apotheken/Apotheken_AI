from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator


class PresentationSlideDraft(BaseModel):
    layout: Literal[
        "callout_bullets",
        "hero_cards",
        "process_steps",
        "table",
        "two_column",
        "takeaway",
        "section",
        "bullets",
    ] = "callout_bullets"
    category_tag: str = "Riesinger Fortbildung"
    title: str
    subtitle: str = ""
    bullets: list[str] = Field(default_factory=list)
    callout_title: str = "Praxis-Tipp & Merke"
    callout_bullets: list[str] = Field(default_factory=list)
    cards: list[dict[str, str]] = Field(default_factory=list)
    table_headers: list[str] = Field(default_factory=list)
    table_rows: list[list[str]] = Field(default_factory=list)
    left_title: str = ""
    left_bullets: list[str] = Field(default_factory=list)
    right_title: str = ""
    right_bullets: list[str] = Field(default_factory=list)
    speaker_notes: str = ""


class PresentationDeckDraft(BaseModel):
    title: str
    subtitle: str = ""
    executive_summary: str = ""
    slides: list[PresentationSlideDraft] = Field(min_length=1)


class SopDraft(BaseModel):
    title: str
    slug: str = ""
    roles: list[str] = Field(default_factory=lambda: ["Mitarbeiter", "PTA", "PKA", "Apotheker"])
    tldr_checklist: list[str] = Field(min_length=1)
    detailed_guide_md: str
    concrete_examples_md: str = ""
    pitfalls_table_md: str = ""
    onboarding_quiz_md: str = ""


class Din5008Section(BaseModel):
    heading: str = ""
    body: str


class Din5008LetterDraft(BaseModel):
    subject: str
    filename_slug: str = ""
    recipient_lines: list[str] = Field(default_factory=list)
    meta_fields: dict[str, str] = Field(default_factory=dict)
    salutation: str = "Sehr geehrte Damen und Herren,"
    sections: list[Din5008Section] = Field(min_length=1)
    attachments: list[str] = Field(default_factory=list)


class ContractClause(BaseModel):
    heading: str
    body: str


class ArbeitsvertragDraft(BaseModel):
    title: str
    employer_block: str
    employee_block: str
    clauses: list[ContractClause] = Field(min_length=1)


class ArbeitszeugnisDraft(BaseModel):
    title: str
    intro_paragraph: str
    duties_bullets: list[str] = Field(default_factory=list)
    evaluation_paragraphs: list[str] = Field(min_length=1)
    closing_paragraph: str


class StellenbeschreibungSection(BaseModel):
    heading: str
    body: str = ""
    bullets: list[str] = Field(default_factory=list)


class StellenbeschreibungDraft(BaseModel):
    title: str
    meta_card: dict[str, str] = Field(default_factory=dict)
    sections: list[StellenbeschreibungSection] = Field(min_length=1)


class PersonalTriage(BaseModel):
    first_name: str = ""
    last_name: str = ""
    salutation: str = "Frau"
    birth_date: str = ""
    address: str = ""
    start_date: str = ""
    end_date: str = ""
    gross_salary_eur: str = ""
    weekly_hours: str = "40"
    deputy_name: str = ""
    other_person_names: list[str] = Field(default_factory=list)
    branch: str = "wertingen"
    position: str = "Apotheken-Mitarbeiter/in"
    overall_grade: int = 1
    explicit_intent: str = "auto"
    key_duties: list[str] = Field(default_factory=list)
    goals_and_profile: str = ""

    @field_validator("weekly_hours", mode="before")
    @classmethod
    def _coerce_hours(cls, val: object) -> str:
        return "40" if val in (None, "") else str(val)

    @field_validator("overall_grade", mode="before")
    @classmethod
    def _coerce_grade(cls, val: object) -> int:
        if val in (None, ""):
            return 1
        g = int(val)  # type: ignore[arg-type]
        return max(1, min(4, g))
