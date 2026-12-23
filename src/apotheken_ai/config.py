from functools import lru_cache
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Lemonade Server (local inference on pve-intern)
    lemonade_base_url: str = "http://10.0.20.10:13305/v1"
    lemonade_api_key: str = "lemonade"
    lemonade_chat_model: str = "Qwen3.8-27B-GGUF-Q4_K_M"
    lemonade_fast_model: str = "Qwen4-35B-A3B-GGUF"
    lemonade_embed_model: str = "nomic-embed-text-v2-moe-GGUF"
    lemonade_embed_dim: int = 768
    lemonade_rerank_model: str = "bge-reranker-v2-m3-GGUF"
    lemonade_whisper_model: str = "Whisper-Large-v3-Turbo"
    lemonade_tts_model: str = "OpenMOSS-TTS"
    lemonade_tts_fallback_model: str = "kokoro-german"

    # Google Gemini (primary + automatic model cascade & paid media capabilities)
    gemini_api_key: str = ""
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai/"
    gemini_model: str = "gemini-4-carbon"
    gemini_fallback_models: list[str] = [
        "gemini-3.8-flash",
        "gemini-3.5-flash",
        "gemini-2.5-pro",
        "gemini-2.5-flash",
        "gemini-3.5-flash-lite",
    ]
    gemini_articles_enabled: bool = True
    gemini_content_studio_enabled: bool = True
    gemini_image_model: str = "gemini-3.1-flash-image"
    gemini_image_fallback_models: list[str] = [
        "gemini-3-pro-image",
        "gemini-2.5-flash-image",
    ]
    gemini_enable_ai_visuals: bool = True
    gemini_tts_model: str = "gemini-3.8-flash-tts"
    gemini_tts_fallback_models: list[str] = [
        "gemini-2.5-flash-preview-tts",
    ]
    gemini_tts_voice: str = "Charon"
    gemini_enable_cloud_tts: bool = True
    gemini_veo_model: str = "veo-3.1-fast-generate-001"
    gemini_veo_fallback_models: list[str] = [
        "veo-3.0-fast-generate-001",
        "veo-3.0-generate-001",
    ]
    gemini_enable_veo_broll: bool = False

    # Nextcloud (outbound HTTPS via reverse proxy — separate staff & HR accounts)
    nextcloud_url: str = "https://nextcloud.apo-riesinger.de"
    nextcloud_user: str = "ai-brain"
    nextcloud_password: str = ""
    nextcloud_hr_user: str = "ai-hr-brain"
    nextcloud_hr_password: str = ""

    # Vector DB (Qdrant on pve-agent)
    qdrant_url: str = "http://127.0.0.1:6333"
    qdrant_collection: str = "riesinger_brain"
    website_qdrant_collection: str = "riesinger_website_public"
    website_kb_nc_path: str = "KI-Workspace/20_Website-Bot-Wissen"
    website_rag_context_url: str = "https://riesinger24.de/api/rag/rag-context.md"
    content_scaffolds_nc_path: str = "KI-Workspace/02_Master-Vorlagen/Content-Scaffolds"
    voice_sample_nc_path: str = "KI-Workspace/02_Master-Vorlagen/Stimmprobe"
    content_packs_nc_dir: str = "KI-Workspace/01_KI-Review-Staging/Content-Pakete"
    social_archive_nc_dir: str = "KI-Workspace/30_Social-Media-Archiv"

    # Heavy media rendering service (HyperFrames + FFmpeg on pve-intern)
    media_renderer_url: str = ""
    media_renderer_api_key: str = ""

    # Optional social publisher credentials (all optional; manual/archive works without them)
    meta_page_access_token: str = ""
    meta_fb_page_id: str = ""
    meta_ig_user_id: str = ""
    meta_graph_api_version: str = "v21.0"
    google_gbp_account_id: str = ""
    google_gbp_location_ids: str = ""
    google_gbp_access_token: str = ""
    youtube_client_id: str = ""
    youtube_client_secret: str = ""
    youtube_refresh_token: str = ""
    tiktok_access_token: str = ""
    social_publish_webhook_url: str = ""
    social_publish_webhook_token: str = ""

    # Orchestrator auth, concurrency & job retention
    orchestrator_api_key: str = ""
    orchestrator_staff_api_key: str = ""
    orchestrator_role_tokens_json: str = ""
    orchestrator_website_api_key: str = ""
    gemini_timeout_seconds: float = 105.0
    local_llm_concurrency: int = 1
    cloud_llm_concurrency: int = 3
    agents_dir: Path = Path("agents")
    data_dir: Path = Path("data")
    job_retention_hours: int = 168
    hr_job_retention_hours: int = 24


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
