"""Pydantic v2 models for external configuration, reports, and AI payloads.

Internal runtime results and database row structures stay as lightweight
`dataclasses` in their respective modules. These models strictly validate
external YAML files, private JSON review/recovery manifests, and AI replies.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)

from scripts.core.domain.enums import SecurityFlag
from scripts.core.domain.path_rules import validate_name_component, validate_relative_path

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CASE_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _valid_regex(pattern: str) -> str:
    """Check that a configured pattern can be used for case-insensitive matching."""
    try:
        re.compile(pattern, re.IGNORECASE)
    except re.error as exc:
        raise ValueError(f"Invalid regex: {exc}") from exc
    return pattern


RegexPattern = Annotated[str, AfterValidator(_valid_regex)]


class SourceConfig(BaseModel):
    """One root directory configured under `sources:` in `config.local.yaml`."""

    model_config = ConfigDict(extra="allow")

    source_id: str = Field(min_length=1)
    path: str = Field(min_length=1)
    enabled: bool = True
    recursive: bool = True


class AIProviderConfig(BaseModel):
    """Raw provider configuration block (`ai_api:` or legacy `dial_api:`)."""

    model_config = ConfigDict(extra="ignore")

    provider: Literal["dial", "openai_compatible"] = "openai_compatible"
    enabled: bool = False
    base_url: str = ""
    model: str = ""
    api_version: str | None = None
    keychain_service: str | None = None
    api_key_env: str | None = None
    timeout_seconds: int = Field(default=120, ge=1)

    @field_validator("provider", mode="before")
    @classmethod
    def _normalize_provider(cls, value: object) -> str:
        """Normalize provider name to lowercase stripped string."""
        return str(value or "openai_compatible").strip().lower()

    @field_validator("base_url", mode="before")
    @classmethod
    def _normalize_base_url(cls, value: object) -> str:
        """Strip whitespace and trailing slash from `base_url`."""
        return str(value or "").strip().rstrip("/")

    @field_validator("model", mode="before")
    @classmethod
    def _normalize_model(cls, value: object) -> str:
        """Strip whitespace from `model`."""
        return str(value or "").strip()

    @field_validator("api_version", mode="before")
    @classmethod
    def _normalize_api_version(cls, value: object) -> str | None:
        """Convert blank strings to None for optional `api_version`."""
        text = str(value or "").strip()
        return text or None

    @field_validator("timeout_seconds", mode="before")
    @classmethod
    def _normalize_timeout(cls, value: object) -> int:
        """Coerce unset/empty timeout values to the 120-second default."""
        return int(value or 120)


class RecognitionConfig(BaseModel):
    """Optional overrides for `vault content-review --recognize`."""

    model_config = ConfigDict(extra="ignore")

    tesseract_langs: str = "eng+rus+ukr+bul+ron+deu+fra"
    workers: int = Field(default=2, ge=1)
    agent_review_below: float = Field(default=0.75, ge=0.0, le=1.0)
    dial_context: str = ""
    timeout_seconds: int = Field(default=120, ge=1)
    use_rapidocr: bool = False


def _validate_relative_posix_path(value: str, label: str) -> str:
    """Require a safe relative POSIX path without traversal or control characters."""
    if not value.strip() or any(ord(char) < 32 for char in value):
        raise ValueError(f"{label} must be a non-empty relative POSIX path")
    validate_relative_path(value, label=label)
    return value


def _validate_relative_target_root(value: str) -> str:
    """Require a safe relative POSIX subdirectory without traversal or control characters."""
    return _validate_relative_posix_path(value, "target_root")


RelativeTargetRoot = Annotated[str, Field(min_length=1), AfterValidator(_validate_relative_target_root)]


class _BaseSyncTarget(BaseModel):
    """Shared optional flags across all sync target kinds."""

    model_config = ConfigDict(extra="allow")

    include_in_all: bool | None = None
    exclude_rules: list[str] = Field(default_factory=list)


class RcloneSyncTarget(_BaseSyncTarget):
    """Sync target backed by `rclone sync`."""

    kind: Literal["rclone"] = "rclone"
    rclone_remote: str = Field(min_length=1)
    target_root: RelativeTargetRoot
    source_path: str | None = None
    ignore_case: bool = False

    @field_validator("rclone_remote")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        """Reject whitespace-only remote strings."""
        if not value.strip():
            raise ValueError("must be a non-empty string")
        return value


class MountSyncTarget(_BaseSyncTarget):
    """Sync target backed by a locally mounted filesystem via `rsync`."""

    kind: Literal["mount"] = "mount"
    mount_path: str = Field(min_length=1)
    target_root: RelativeTargetRoot

    @field_validator("mount_path")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        """Reject whitespace-only mount strings."""
        if not value.strip():
            raise ValueError("must be a non-empty string")
        return value


class SshSyncTarget(_BaseSyncTarget):
    """Sync target backed by `rsync` over SSH."""

    kind: Literal["ssh"] = "ssh"
    host: str = Field(min_length=1)
    port: int = Field(ge=1, le=65535)
    user: str = Field(min_length=1)
    remote_path: str = Field(min_length=1)

    @field_validator("host", "user", "remote_path")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        """Reject whitespace-only SSH target fields."""
        if not value.strip():
            raise ValueError("must be a non-empty string")
        return value


SyncTargetConfig = Annotated[
    RcloneSyncTarget | MountSyncTarget | SshSyncTarget,
    Field(discriminator="kind"),
]


class MediaFilterLocalConfig(BaseModel):
    """Private regex exceptions merged into `media_filter.yaml`."""

    model_config = ConfigDict(extra="allow")

    keep_path_patterns: list[RegexPattern] = Field(default_factory=list)


class VaultConfig(BaseModel):
    """Schema for `config/config.local.yaml`."""

    model_config = ConfigDict(extra="allow")

    vault_root: str = Field(min_length=1)
    db_path: str = "_META/vault.db"
    sources: list[SourceConfig] = Field(default_factory=list)
    inbox_paths: list[str] | None = None
    media_filter_local: MediaFilterLocalConfig | None = None
    sync_targets: dict[str, SyncTargetConfig] = Field(default_factory=dict)
    ai_api: dict[str, Any] | None = None
    dial_api: dict[str, Any] | None = None
    recognition: RecognitionConfig | None = None

    @field_validator("db_path")
    @classmethod
    def _validate_database_path(cls, value: str) -> str:
        """Require the database filename to be relative to the vault."""
        validate_relative_path(value, label="db_path")
        return value

    @field_validator("sync_targets", mode="before")
    @classmethod
    def _infer_legacy_sync_target_kinds(cls, value: object) -> object:
        """Infer target kinds for legacy configurations that omit the `kind` field."""
        if not isinstance(value, dict):
            return value

        targets: dict[str, Any] = {}
        for name, config in value.items():
            if not isinstance(config, dict) or "kind" in config:
                targets[name] = config
            elif "rclone_remote" in config or "source_path" in config:
                targets[name] = {**config, "kind": "rclone"}
            elif "mount_path" in config:
                targets[name] = {**config, "kind": "mount"}
            elif any(key in config for key in ("host", "port", "user", "remote_path")):
                targets[name] = {**config, "kind": "ssh"}
            else:
                targets[name] = config
        return targets


class RuleCategory(BaseModel):
    """Single deterministic category entry inside `config/rules.yaml`."""

    model_config = ConfigDict(extra="allow")

    id: str = ""
    patterns: list[RegexPattern] = Field(default_factory=list)
    target_rel_path: str | None = None
    media_class: str | None = None
    security_flag: SecurityFlag | None = None
    override_learned_route: StrictBool = False

    @field_validator("target_rel_path")
    @classmethod
    def _validate_target_rel_path(cls, value: str | None) -> str | None:
        """Require non-null rule destinations to be safe vault-relative POSIX paths."""
        if value is None:
            return None
        return _validate_relative_posix_path(value, "target_rel_path")


class RulesConfig(BaseModel):
    """Top-level shape of `config/rules.yaml`."""

    model_config = ConfigDict(extra="allow")

    categories: list[RuleCategory] = Field(default_factory=list)
    never_send_to_llm: list[RegexPattern] = Field(default_factory=list)
    never_sync_to_onedrive: list[RegexPattern] = Field(default_factory=list)


class KeepExceptions(BaseModel):
    """Path and filename patterns that override `regular_media` exclusion."""

    model_config = ConfigDict(extra="allow")

    path_patterns: list[RegexPattern] = Field(default_factory=list)
    filename_patterns: list[RegexPattern] = Field(default_factory=list)


class MediaFilterConfig(BaseModel):
    """Top-level shape of `config/media_filter.yaml`."""

    model_config = ConfigDict(extra="allow")

    system_junk_filenames: list[str] = Field(default_factory=list)
    system_junk_filename_patterns: list[RegexPattern] = Field(default_factory=list)
    system_junk_path_patterns: list[RegexPattern] = Field(default_factory=list)
    document_extensions: list[str] = Field(default_factory=list)
    regular_media_extensions: list[str] = Field(default_factory=list)
    regular_media_filename_patterns: list[RegexPattern] = Field(default_factory=list)
    regular_media_source_dirs: list[str] = Field(default_factory=list)
    keep_exceptions: KeepExceptions = Field(default_factory=KeepExceptions)


class RouteEntryModel(BaseModel):
    """Raw declarative routing rule inside a `content-plan` routes YAML file."""

    model_config = ConfigDict(extra="forbid")

    folder: str
    path_prefix: str | None = None
    name: str | None = None

    @field_validator("folder")
    @classmethod
    def _validate_folder(cls, value: str) -> str:
        """Normalize and require a safe, non-hidden vault-relative folder."""
        cleaned = value.strip("/")
        if not cleaned:
            raise ValueError("Route needs a folder")
        validate_relative_path(cleaned, label="route folder", reject_hidden_or_reserved=True)
        return cleaned

    @model_validator(mode="after")
    def _require_condition(self) -> RouteEntryModel:
        """Require at least one match condition (`path_prefix` or `name`)."""
        if not self.path_prefix and not self.name:
            raise ValueError("Route needs path_prefix or name")
        if self.name:
            try:
                re.compile(self.name, re.IGNORECASE)
            except re.error as exc:
                raise ValueError(f"Invalid name pattern: {exc}") from exc
        return self


class RoutesFileModel(BaseModel):
    """Validated shape of a `config/routes/*.yaml` file."""

    model_config = ConfigDict(extra="allow")

    routes: list[RouteEntryModel] = Field(default_factory=list)
    renames: dict[str, str] = Field(default_factory=dict)
    dates: dict[str, str] = Field(default_factory=dict)

    @field_validator("renames")
    @classmethod
    def _validate_renames(cls, value: dict[str, str]) -> dict[str, str]:
        """Ensure every rename description is a single safe, visible name component."""
        for key, description in value.items():
            validate_name_component(description, label=f"renames[{key!r}]")
            if description.startswith("."):
                raise ValueError(f"renames[{key!r}] must not start with a dot")
        return value

    @field_validator("dates")
    @classmethod
    def _validate_dates(cls, value: dict[str, str]) -> dict[str, str]:
        """Ensure every forced date is a past YYYY-MM-DD calendar date after 1950."""
        today = date.today().isoformat()
        for key, raw in value.items():
            if not isinstance(raw, str) or not _ISO_DATE_RE.match(raw) or not ("1950" < raw <= today):
                raise ValueError(f"dates[{key!r}] must be a past YYYY-MM-DD date")
        return value


class ClassificationSuggestion(BaseModel):
    """Single item returned by the batch AI classifier (`dial_api`)."""

    model_config = ConfigDict(extra="ignore")

    id: StrictInt
    suggested_target_rel_path: str
    suggested_category: str
    confidence: float = Field(ge=0.0, le=1.0)
    rationale: str


class PassportFolderEntry(BaseModel):
    """Folder entry inside a passport/content review report."""

    model_config = ConfigDict(extra="allow")

    current_path: str
    suggested_folder_name: str | None


class PassportFileEntry(BaseModel):
    """File entry inside a passport/content review report."""

    model_config = ConfigDict(extra="allow")

    current_path: str
    record_id: StrictInt | None
    sha256: str
    suggested_file_name: str | None = None
    suggested_folder: str | None = None
    document_date: str | None = None
    error: str | None = Field(default=None, min_length=1)
    requires_review: Literal[True]

    @model_validator(mode="after")
    def _require_record_for_valid_entry(self) -> PassportFileEntry:
        """Allow missing record IDs only on entries that report an error."""
        if self.record_id is None and self.error is None:
            raise ValueError("A file entry without an error requires a database record id")
        return self

    @field_validator("sha256")
    @classmethod
    def _valid_sha256(cls, value: str) -> str:
        """Ensure digest is a lowercase 64-character hex string."""
        if _SHA256_RE.fullmatch(value) is None:
            raise ValueError("Invalid SHA-256 digest")
        return value


class PassportReportModel(BaseModel):
    """Schema validating a passport or content-review report before apply."""

    model_config = ConfigDict(extra="allow")

    version: Literal[1]
    folder: str
    applied: bool = False
    content_review: bool = False
    folders: list[PassportFolderEntry] = Field(min_length=1)
    entries: list[PassportFileEntry] = Field(min_length=1)


class SignedEntryModel(BaseModel):
    """One entry in a `signed-review` manifest."""

    model_config = ConfigDict(extra="allow")

    record_id: int
    current_path: str
    source_file_name: str | None = None
    sha256: str
    suggested_file_name: str | None = None
    suggested_folder: str | None = None
    case_id: str | None = None

    @field_validator("record_id", mode="before")
    @classmethod
    def _strict_int(cls, value: object) -> int:
        """Reject booleans passed where an integer database id is expected."""
        if type(value) is not int:
            raise ValueError("Invalid record ID")
        return value

    @field_validator("sha256")
    @classmethod
    def _valid_sha256(cls, value: str) -> str:
        """Ensure digest is a lowercase 64-character hex string."""
        if _SHA256_RE.fullmatch(value) is None:
            raise ValueError("Invalid SHA-256 digest")
        return value

    @field_validator("case_id")
    @classmethod
    def _valid_case_id(cls, value: str | None) -> str | None:
        """Restrict case IDs to safe identifier characters."""
        if value is not None and _CASE_ID_RE.fullmatch(value) is None:
            raise ValueError("Invalid case ID")
        return value


class SignedReportModel(BaseModel):
    """Schema validating a `signed-review` manifest before apply or flag refresh."""

    model_config = ConfigDict(extra="allow")

    version: Literal[1]
    folder: str
    explicit_companions: list[int] = Field(default_factory=list)
    required_cases: dict[str, list[int]] = Field(default_factory=dict)
    entries: list[SignedEntryModel] = Field(min_length=1)


class PendingJournalMove(BaseModel):
    """Single file move entry inside a `signed-move` pending recovery journal."""

    model_config = ConfigDict(extra="allow")

    record_id: int
    current_path: str
    applied_path: str
    sha256: str

    @field_validator("record_id", mode="before")
    @classmethod
    def _strict_int(cls, value: object) -> int:
        """Reject booleans passed where an integer database id is expected."""
        if type(value) is not int:
            raise ValueError("Invalid journal record")
        return value

    @field_validator("sha256")
    @classmethod
    def _valid_sha256(cls, value: str) -> str:
        """Ensure digest is a lowercase 64-character hex string."""
        if _SHA256_RE.fullmatch(value) is None:
            raise ValueError("Invalid journal SHA-256 digest")
        return value


class PendingJournalModel(BaseModel):
    """Schema validating a pending protected-file move recovery journal."""

    model_config = ConfigDict(extra="allow")

    version: Literal[1]
    folder_rename: dict[str, str] | None = None
    moves: list[PendingJournalMove] = Field(min_length=1)


class ReconcileEntryModel(BaseModel):
    """Single missing-copy record inside a `reconcile-missing` review report."""

    model_config = ConfigDict(extra="forbid")

    id: StrictInt = Field(ge=1)
    sha256: StrictStr
    vault_path: StrictStr = Field(min_length=1)

    @field_validator("sha256")
    @classmethod
    def _valid_sha256(cls, value: str) -> str:
        """Ensure digest is a lowercase 64-character hex string."""
        if _SHA256_RE.fullmatch(value) is None:
            raise ValueError("Invalid SHA-256 digest")
        return value

    @field_validator("vault_path")
    @classmethod
    def _valid_vault_path(cls, value: str) -> str:
        """Ensure `vault_path` is a safe relative vault path."""
        validate_relative_path(value, label="vault_path", reject_backslashes=False)
        return value


class ReconcileReportModel(BaseModel):
    """Schema validating a `reconcile-missing` review report."""

    model_config = ConfigDict(extra="allow")

    version: Literal[1]
    vault_root: str
    folder: str
    entries: list[ReconcileEntryModel]


class DuplicateExactGroupModel(BaseModel):
    """Byte-identical group inside a `duplicates` review report."""

    model_config = ConfigDict(extra="allow")

    sha256: StrictStr
    keep: list[StrictStr]
    remove: list[StrictStr]


class DuplicateImageMemberModel(BaseModel):
    """One image of a perceptual-similarity cluster."""

    model_config = ConfigDict(extra="allow")

    path: StrictStr
    sha256: StrictStr


class DuplicateImageClusterModel(BaseModel):
    """Perceptually similar images inside a `duplicates` review report."""

    model_config = ConfigDict(extra="allow")

    members: list[DuplicateImageMemberModel]
    keep: list[StrictStr]
    remove: list[StrictStr] = Field(default_factory=list)


class DuplicateReportModel(BaseModel):
    """Schema validating a `duplicates` review report."""

    model_config = ConfigDict(extra="allow")

    version: Literal[1]
    vault_root: str
    exact_groups: list[DuplicateExactGroupModel]
    similar_images: list[DuplicateImageClusterModel] = Field(default_factory=list)
