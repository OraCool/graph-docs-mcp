"""Environment-driven settings."""

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class DocsSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=None, extra="ignore", populate_by_name=True)

    docs_drive_id: str
    docs_root: str = ""
    docs_protected_prefixes: str = ""
    azure_client_id: str = ""
    max_file_bytes: int = Field(20_000_000, gt=0)
    max_text_chars: int = Field(200_000, gt=0)
    mcp_host: str = "127.0.0.1"
    mcp_port: int = Field(8000, gt=0)
    log_level: str = "WARNING"

    @field_validator("docs_protected_prefixes")
    @classmethod
    def _prefixes_are_names(cls, v: str) -> str:
        if "/" in v or "\\" in v:
            raise ValueError("protected prefixes are file-name prefixes, not paths (no '/' or '\\')")
        return v

    @property
    def protected_prefixes(self) -> tuple[str, ...]:
        return tuple(p.strip() for p in self.docs_protected_prefixes.split(",") if p.strip())
