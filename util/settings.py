"""
settings.py - Configuration settings for the application.

Rf. https://docs.pydantic.dev/latest/concepts/pydantic_settings/
"""
from typing import Optional
from pydantic_settings import BaseSettings

class Settings(BaseSettings):
    # Server name (human meaning)
    id: str = ""
    version: str = ""

    # Local File Cache
    opinion_local_path: str = "./scotx"
    posts_local_path: str = "./draft_posts"

    # Google Sheets Table
    google_sheet_name: str = "Texas Appellate Blog Tracker"
    json_keyfile: str = "attorney-bot-290510-ce9813b675da.json"
    # AI Parameters
    # max_opinion_size: character ceiling on the triage read only -- the first
    # few pages taken at scrape time to classify the case and pull the caption
    # data. Blog post and Q&A generation read the opinion in full and are not
    # capped: the court's reasoning is at the end, so trimming the front of a
    # long opinion removes exactly the part worth analysing.
    max_opinion_size: int = 12000

    # Twilio Settings
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_phone_number: str = ""
    operator_phone_number: str = ""

    # ClickSend Settings (alternative SMS gateway)
    clicksend_username: str = ""
    clicksend_api_key: str = ""
    clicksend_phone_number: str = ""
    clicksend_webhook_token: str = ""  # shared secret appended to the webhook URL as ?token=

    # Telegram Bot Settings (alternative messaging channel)
    telegram_bot_token: str = ""        # from @BotFather
    telegram_chat_id: str = ""          # operator's numeric chat_id
    telegram_webhook_secret: str = ""   # sent by Telegram in X-Telegram-Bot-Api-Secret-Token

    notification_vendor: str = "twilio"  # Options: "twilio", "clicksend", "telegram"

    # For Posting to Blog
    wp_base_url: str = "https://thomasjdaley.com/wp-json/wp/v2"
    wp_username: str = "tdaley"
    wp_app_password: str = ""
    author_id: int = 3
    scotx_category_ids: tuple[int, ...] = (0,0)
    scotx_tag_ids: tuple[int, ...] = (0,0)
    scotx_media_id: int = 771
    coatx_category_ids: tuple[int, ...] = (0,0)
    coatx_tag_ids: tuple[int, ...] = (0,0)
    coatx_media_id: int = 771

    # For Copying from Blog to Landing Page
    wp_coatx_tag: str = 'COATX'
    wp_post_tag: str = "ok_to_publish"
    wp_error_tag: str = "publication_failed"
    wp_success_tag: str = "published_to_landing_pages"
    wp_review_tag: str = "needs-human-review"

    # Instagram
    instagram_firm_name: str = "KoonsFuller Family Law"  # shown on carousel slides
    instagram_access_token: str = ""
    instagram_app_secret: str = ""
    instagram_app_id: str = ""
    instagram_app_name: str = ""
    instagram_user_name: str = ""
    instagram_user_id: str = ""
    instagram_agent_vendor: str = ""  # blank = llm_vendor
    instagram_agent_model: str = ""   # blank = that vendor's default model
    instagram_graph_url: str = "https://graph.instagram.com/v25.0"
    instagram_ok_tag: str = "ok_for_instagram"          # WP tag: approved to post
    instagram_done_tag: str = "published_to_instagram"  # WP tag: posted
    instagram_failed_tag: str = "instagram_failed"      # WP tag: needs a human
    instagram_ok_category: str = "instagram"
    instagram_bucket: str = "instagram-media"           # public Supabase Storage bucket
    instagram_max_posts_per_run: int = 1                # spread posts out across runs
    instagram_roundup_max_slides: int = 5               # cases featured on a roundup carousel
    instagram_token_file: str = "instagram_token.json"  # refreshed token is persisted here

    # Threads
    threads_access_token: str = ""
    threads_app_secret: str = ""
    threads_app_id: str = ""
    threads_app_name: str = ""
    threads_user_name: str = ""
    threads_user_id: str = "<not used>"
    threads_agent_vendor: str = ""  # blank = llm_vendor
    threads_agent_model: str = ""   # blank = that vendor's default model
    threads_graph_url: str = "https://graph.threads.net/v1.0"
    threads_ok_tag: str = "ok_for_threads"          # WP tag: approved to post
    threads_done_tag: str = "published_to_threads"  # WP tag: posted
    threads_failed_tag: str = "threads_failed"      # WP tag: needs a human
    threads_token_file: str = "threads_token.json"

    # Facebook
    facebook_page_access_token: str = ""
    facebook_user_access_token: str = ""
    facebook_page_id: str = ""
    facebook_app_scoped_user_id: str = ""
    facebook_app_id: str = ""
    facebook_agent_vendor: str = ""  # blank = llm_vendor
    facebook_agent_model: str = ""   # blank = that vendor's default model
    facebook_graph_url: str = "https://graph.facebook.com/v25.0"
    facebook_ok_tag: str = "ok_for_facebook"          # WP tag: approved to post
    facebook_done_tag: str = "published_to_facebook"  # WP tag: posted
    facebook_failed_tag: str = "facebook_failed"      # WP tag: needs a human
    facebook_token_file: str = "facebook_token.json"

    # Threads + Facebook (social/). Per-channel WP tags are derived from the
    # channel name: ok_for_<channel>, published_to_<channel>, <channel>_failed.
    social_audience_attorneys_tag: str = "audience_attorneys"  # optional WP override tag
    social_audience_public_tag: str = "audience_public"        # optional WP override tag
    social_max_posts_per_run: int = 1
    social_news_category: str = "news"  # hand-made artwork; Facebook keeps the link preview
    social_scheduled_channels: str = "instagram,facebook,threads"  # run by `publish`; remove one to pause it
    social_agent_vendor: str = ""  # blank = llm_vendor
    social_agent_model: str = ""

    # Synopsis posts (synopsis.py): a roundup of several already-published posts.
    # <kind>_ok_tag marks a post as feed material; <kind>_tag marks the roundup
    # itself, and is what drives the social templates for it.
    weekly_synopsis_ok_tag: str = "ok_weekly_synopsis"
    weekly_synopsis_tag: str = "weekly_synopsis"
    scotx_synopsis_ok_tag: str = "ok_scotx_synopsis"
    scotx_synopsis_tag: str = "scotx_synopsis"
    synopsis_category: str = ""        # optional WP category slug for synopsis posts
    synopsis_agent_vendor: str = ""    # blank = llm_vendor
    synopsis_agent_model: str = ""     # blank = that vendor's default model

    # SCOTXBLOG Settings
    table_element_id: str = "stagingDateTable"
    scotx_url: str = "https://data.scotxblog.com/scotx/staging/decided"

    # COA Web site Settings
    coa_base_url: str = "https://search.txcourts.gov/"
    coa_lookback_days: int = 10

    # SCOTX Web site Settings
    scotx_recent_heading: str = "Recently Released"

    # Logging settings
    log_format: str = "{asctime} | {levelname:<8s} | {name:<25s} | {message}"
    log_level: str = "WARNING"  # Default log level for API

    # For handling multiple LLM calls at one time
    max_concurrent_llm_calls: int = 5

    # AI Settings
    llm_vendor: str = "openai"  # Options: 'gemini', 'openai', 'anthropic', 'groq'
    llm_fast_vendor: str = "openai"  # Vendor for fast models
    llm_embedding_vendor: str = "openai"  # Vendor for embedding models
    llm_canonical_question_vendor: str = "anthropic"  # Vendor for canonical question generation
    llm_chat_temperature: float = 0.1
    llm_chat_top_p: float = 0.1
    llm_strategy_temperature: float = 0.7
    llm_strategy_top_p: float = 0.8
    llm_embedding_batch_size: int = 100

    # For SEO Title Agent
    seo_title_vendor: str = "deepseek"  # Vendor for SEO title generation
    seo_title_model: str = "deepseek-chat"  # Model for SEO title generation

    # For Verifier Agent
    verifier_vendor: str = "anthropic"
    verifier_model: str = "claude-opus-4-8"

    # LLM settings
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3-flash-preview"
    gemini_fast_model: str = "gemini-2.0-flash-lite"
    gemini_model_prefix: str = "google-gla"
    gemini_chat_temperature: float = 1.0
    gemini_chat_top_p: float = 0.95
    gemini_embedding_model: str = "gemini-embedding-001"

    openai_api_key: str = ""
    openai_model: str = ""
    openai_fast_model: str = "gpt-5-nano"
    openai_embedding_model: str = "text-embedding-3-small"

    anthropic_api_key: str = ""
    anthropic_model: str = ""
    anthropic_fast_model: str = "claude-haiku-4-5"
    anthropic_canonical_question_model: str = "claude-sonnet-4-20250514"

    groq_api_key: str = ""
    groq_model: str = "groq/compound"
    groq_fast_model: str = "openai/gpt-oss-20b"
    groq_base_url: str = "https://api.groq.ai/v1/"

    deepseek_api_key: str = ""
    deepseek_model: str = "deepseek-reasoner"
    deepseek_fast_model: str = "deepseek-chat"
    deepseek_base_url: str = "https://api.deepseekr.com/v1/"
    deepseek_chat_temperature: float = 0.7

    # Database Settings
    supabase_url: str = ""
    supabase_service_role_key: str = "" 
    
    class Config:
        env_file = ".env"
        extra = "forbid"  # Pydantic will throw an error if unexpected env vars are present

    def getattr(self, item: str, default: Optional[str] = None):
        """Get an attribute from the settings"""
        return getattr(self, item, default)

settings = Settings()
