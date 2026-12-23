from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator


def _clamp_str(value: str, max_len: int) -> str:
    return " ".join(str(value or "").replace("\r\n", "\n").split()).strip()[:max_len]


def _clean_str_list(values: list[str] | None, *, max_items: int, max_len: int) -> list[str]:
    out: list[str] = []
    for v in values or []:
        s = _clamp_str(str(v), max_len)
        if s:
            out.append(s)
        if len(out) >= max_items:
            break
    return out


DEFAULT_CONTENT_CHANNELS: tuple[str, ...] = (
    "instagram",
    "facebook",
    "google",
    "short_video",
    "staff_training",
)


class NewsArticleInput(BaseModel):
    """Normalized article payload passed from riesinger24.de or MCP callers."""

    slug: str = Field(min_length=1, max_length=120)
    title: str = Field(min_length=3, max_length=200)
    category: str = "Gesundheit & Vorsorge"
    summary: str = ""
    meta_description: str = ""
    key_takeaways: list[str] = Field(default_factory=list)
    body_markdown: str = ""
    faq_items: list[dict[str, str]] = Field(default_factory=list)
    sources: list[dict[str, str]] = Field(default_factory=list)
    keywords: str = ""
    product_pzns: list[str] = Field(default_factory=list)
    article_url: str = ""
    status: str = "Draft"
    trigger_source: str = "manual"
    custom_prompt: str = Field(default="", max_length=1500)
    channels: list[str] = Field(default_factory=lambda: list(DEFAULT_CONTENT_CHANNELS))
    ai_mode: Literal["auto", "cloud", "local"] = "auto"
    video_visual_mode: Literal["auto", "standard", "ai_backdrop", "veo_broll"] = "auto"

    @field_validator("article_url", mode="before")
    @classmethod
    def _default_url(cls, value: object) -> str:
        return str(value or "").strip()[:500]

    @field_validator("custom_prompt", mode="before")
    @classmethod
    def _norm_custom_prompt(cls, value: object) -> str:
        return str(value or "").strip()[:1500]

    @field_validator("channels", mode="before")
    @classmethod
    def _norm_channels(cls, value: object) -> list[str]:
        if not isinstance(value, list) or not value:
            return list(DEFAULT_CONTENT_CHANNELS)
        allowed = set(DEFAULT_CONTENT_CHANNELS)
        out: list[str] = []
        for item in value:
            c = str(item or "").strip().lower()
            if c in allowed and c not in out:
                out.append(c)
        return out or list(DEFAULT_CONTENT_CHANNELS)


class InstagramSlide(BaseModel):
    slide_type: Literal["cover", "fact", "tip", "check", "cta"] = "fact"
    badge: str = "APOTHEKEN-TIPP"
    headline: str
    subtext: str = ""
    bullets: list[str] = Field(default_factory=list)

    @field_validator("badge", mode="before")
    @classmethod
    def _norm_badge(cls, value: object) -> str:
        return _clamp_str(str(value or "APOTHEKEN-TIPP"), 32).upper()

    @field_validator("headline", mode="before")
    @classmethod
    def _norm_headline(cls, value: object) -> str:
        return _clamp_str(str(value or ""), 95)

    @field_validator("subtext", mode="before")
    @classmethod
    def _norm_subtext(cls, value: object) -> str:
        return _clamp_str(str(value or ""), 170)

    @field_validator("bullets", mode="before")
    @classmethod
    def _norm_bullets(cls, value: object) -> list[str]:
        if not isinstance(value, list):
            return []
        return _clean_str_list(value, max_items=4, max_len=115)


class InstagramPackSpec(BaseModel):
    slides: list[InstagramSlide] = Field(min_length=3, max_length=7)
    caption: str = ""
    hashtags: list[str] = Field(default_factory=list)
    alt_texts: list[str] = Field(default_factory=list)

    @field_validator("caption", mode="before")
    @classmethod
    def _norm_caption(cls, value: object) -> str:
        return str(value or "").strip()[:1800]

    @field_validator("hashtags", mode="before")
    @classmethod
    def _norm_hashtags(cls, value: object) -> list[str]:
        if not isinstance(value, list):
            return []
        cleaned: list[str] = []
        for tag in value:
            t = _clamp_str(str(tag), 40).lstrip("#").replace(" ", "")
            if t:
                cleaned.append(f"#{t}")
            if len(cleaned) >= 12:
                break
        return cleaned

    @field_validator("alt_texts", mode="before")
    @classmethod
    def _norm_alts(cls, value: object) -> list[str]:
        if not isinstance(value, list):
            return []
        return _clean_str_list(value, max_items=7, max_len=240)


class FacebookPackSpec(BaseModel):
    card_kicker: str = "RIESINGER RATGEBER"
    card_headline: str
    card_highlights: list[str] = Field(default_factory=list)
    post_text: str = ""
    first_comment: str = ""
    hashtags: list[str] = Field(default_factory=list)

    @field_validator("card_kicker", mode="before")
    @classmethod
    def _norm_kicker(cls, value: object) -> str:
        return _clamp_str(str(value or "RIESINGER RATGEBER"), 34).upper()

    @field_validator("card_headline", mode="before")
    @classmethod
    def _norm_headline(cls, value: object) -> str:
        return _clamp_str(str(value or ""), 110)

    @field_validator("card_highlights", mode="before")
    @classmethod
    def _norm_highlights(cls, value: object) -> list[str]:
        if not isinstance(value, list):
            return []
        return _clean_str_list(value, max_items=3, max_len=95)

    @field_validator("post_text", mode="before")
    @classmethod
    def _norm_post(cls, value: object) -> str:
        return str(value or "").strip()[:2200]

    @field_validator("first_comment", mode="before")
    @classmethod
    def _norm_comment(cls, value: object) -> str:
        return str(value or "").strip()[:500]

    @field_validator("hashtags", mode="before")
    @classmethod
    def _norm_tags(cls, value: object) -> list[str]:
        if not isinstance(value, list):
            return []
        out: list[str] = []
        for tag in value:
            t = _clamp_str(str(tag), 40).lstrip("#").replace(" ", "")
            if t:
                out.append(f"#{t}")
            if len(out) >= 6:
                break
        return out


class GoogleBusinessPostSpec(BaseModel):
    card_kicker: str = "RIESINGER APOTHEKEN"
    card_headline: str
    summary: str = ""
    cta_label: str = "MEHR ERFAHREN"
    cta_url: str = ""

    @field_validator("card_kicker", mode="before")
    @classmethod
    def _norm_gkicker(cls, value: object) -> str:
        return _clamp_str(str(value or "RIESINGER APOTHEKEN"), 34).upper()

    @field_validator("card_headline", mode="before")
    @classmethod
    def _norm_gheadline(cls, value: object) -> str:
        return _clamp_str(str(value or ""), 95)

    @field_validator("summary", mode="before")
    @classmethod
    def _norm_gsummary(cls, value: object) -> str:
        return str(value or "").strip()[:1400]

    @field_validator("cta_label", mode="before")
    @classmethod
    def _norm_gcta(cls, value: object) -> str:
        return _clamp_str(str(value or "MEHR ERFAHREN"), 28).upper()

    @field_validator("cta_url", mode="before")
    @classmethod
    def _norm_gurl(cls, value: object) -> str:
        return str(value or "").strip()[:500]


class ShortScene(BaseModel):
    scene_type: Literal["hook", "fact", "tip", "check", "cta"] = "fact"
    badge: str = "FAKT"
    on_screen_title: str
    on_screen_bullets: list[str] = Field(default_factory=list)
    spoken_text: str

    @field_validator("badge", mode="before")
    @classmethod
    def _norm_badge(cls, value: object) -> str:
        return _clamp_str(str(value or "FAKT"), 26).upper()

    @field_validator("on_screen_title", mode="before")
    @classmethod
    def _norm_title(cls, value: object) -> str:
        return _clamp_str(str(value or ""), 72)

    @field_validator("on_screen_bullets", mode="before")
    @classmethod
    def _norm_bullets(cls, value: object) -> list[str]:
        if not isinstance(value, list):
            return []
        return _clean_str_list(value, max_items=3, max_len=78)

    @field_validator("spoken_text", mode="before")
    @classmethod
    def _norm_spoken(cls, value: object) -> str:
        return _clamp_str(str(value or ""), 360)


class ShortVideoSpec(BaseModel):
    video_title: str
    description: str = ""
    hashtags: list[str] = Field(default_factory=list)
    scenes: list[ShortScene] = Field(min_length=4, max_length=6)

    @field_validator("video_title", mode="before")
    @classmethod
    def _norm_vtitle(cls, value: object) -> str:
        return _clamp_str(str(value or ""), 95)

    @field_validator("description", mode="before")
    @classmethod
    def _norm_desc(cls, value: object) -> str:
        return str(value or "").strip()[:1000]

    @field_validator("hashtags", mode="before")
    @classmethod
    def _norm_tags(cls, value: object) -> list[str]:
        if not isinstance(value, list):
            return []
        out: list[str] = []
        for tag in value:
            t = _clamp_str(str(tag), 40).lstrip("#").replace(" ", "")
            if t:
                out.append(f"#{t}")
            if len(out) >= 8:
                break
        return out


class HvDialogue(BaseModel):
    situation: str
    customer_question: str
    recommended_answer: str
    follow_up_question: str = ""

    @field_validator("situation", "customer_question", "recommended_answer", "follow_up_question", mode="before")
    @classmethod
    def _norm_str(cls, value: object) -> str:
        return _clamp_str(str(value or ""), 450)


class QuizItem(BaseModel):
    question: str
    options: list[str] = Field(default_factory=list)
    correct_answer: str
    explanation: str = ""

    @field_validator("question", "correct_answer", "explanation", mode="before")
    @classmethod
    def _norm_str(cls, value: object) -> str:
        return _clamp_str(str(value or ""), 320)

    @field_validator("options", mode="before")
    @classmethod
    def _norm_opts(cls, value: object) -> list[str]:
        if not isinstance(value, list):
            return []
        return _clean_str_list(value, max_items=4, max_len=140)


class TrainingSection(BaseModel):
    heading: str
    duration_hint: str = "2 Min."
    talking_points: list[str] = Field(default_factory=list)
    speaker_cue: str = ""

    @field_validator("heading", mode="before")
    @classmethod
    def _norm_heading(cls, value: object) -> str:
        return _clamp_str(str(value or ""), 110)

    @field_validator("duration_hint", mode="before")
    @classmethod
    def _norm_dur(cls, value: object) -> str:
        return _clamp_str(str(value or "2 Min."), 24)

    @field_validator("talking_points", mode="before")
    @classmethod
    def _norm_pts(cls, value: object) -> list[str]:
        if not isinstance(value, list):
            return []
        return _clean_str_list(value, max_items=5, max_len=240)

    @field_validator("speaker_cue", mode="before")
    @classmethod
    def _norm_cue(cls, value: object) -> str:
        return _clamp_str(str(value or ""), 280)


class StaffTrainingScriptSpec(BaseModel):
    title: str
    subtitle: str = "Team-Briefing für Apotheker, PTA & PKA"
    duration_minutes: int = Field(default=10, ge=5, le=45)
    target_roles: list[str] = Field(default_factory=lambda: ["Apotheker", "PTA", "PKA"])
    learning_objectives: list[str] = Field(default_factory=list)
    key_facts: list[str] = Field(default_factory=list)
    hv_dialogues: list[HvDialogue] = Field(default_factory=list)
    red_flags_arztverweis: list[str] = Field(default_factory=list)
    moderator_script_sections: list[TrainingSection] = Field(default_factory=list)
    quiz_questions: list[QuizItem] = Field(default_factory=list)

    @field_validator("title", mode="before")
    @classmethod
    def _norm_title(cls, value: object) -> str:
        return _clamp_str(str(value or ""), 120)

    @field_validator("subtitle", mode="before")
    @classmethod
    def _norm_subtitle(cls, value: object) -> str:
        return _clamp_str(str(value or "Team-Briefing für Apotheker, PTA & PKA"), 160)

    @field_validator("target_roles", mode="before")
    @classmethod
    def _norm_roles(cls, value: object) -> list[str]:
        if not isinstance(value, list) or not value:
            return ["Apotheker", "PTA", "PKA"]
        return _clean_str_list(value, max_items=6, max_len=32) or ["Apotheker", "PTA", "PKA"]

    @field_validator("learning_objectives", "key_facts", "red_flags_arztverweis", mode="before")
    @classmethod
    def _norm_lists(cls, value: object) -> list[str]:
        if not isinstance(value, list):
            return []
        return _clean_str_list(value, max_items=6, max_len=240)
