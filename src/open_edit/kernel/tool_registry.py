"""Pydantic-backed registry of Open Edit tool argument schemas.

Single source of truth for the 4 pillar tools' plus the 2 render-job
helper tools' argument shapes, JSON schema generation, and LLM
tool-call validation.
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from open_edit.render.preview_manifest import PreviewRange

_QUERY_PROJECT_DESC = (
    "Inspect project state with get_editing_context (selection, region, revision), list_assets, "
    "inspect_media (asset_hash, optional start_sec/end_sec, frames 1..12, transcript_limit 0..500), "
    "or get_history. inspect_media returns timestamped visual references and a bounded transcript. "
    "Use describe with params.name for operation parameters; omit name to list capabilities. "
    "Fetch source, full timelines and specialized analysis only when needed."
)
_EDIT_PROJECT_DESC = (
    "Edit the project. Common operations: ingest_local, add_clip, trim_clip, remove_clip, "
    "change_clip_speed, set_audio_gain. apply_studio_changes batches IR ops and objects "
    "atomically with expected_revision, changes, ops and label. undo/redo use expected_revision. "
    "Use propose_studio_changes to request approval without editing. query_project describe gives parameters. "
    "run_script supports arbitrary IR edits. Existing project formats remain supported."
)
_MAKE_VIDEO_DESC = (
    "Build a whole video from one description and export it. Animated HTML scenes, films, still pictures, voice, music and "
    "sound effects go in one spec; Orca draws only the scenes that changed, updates the timeline as one undo step, exports, "
    "checks the result and writes the output file. Calling it again with the same spec is safe and quick. "
    "Waits up to wait_sec, then returns a job_id; the work continues by itself."
)
_LOOK_DESC = (
    "See pictures at once, without rendering: the timeline, an animated .html scene, any media file, or source='render' for the "
    "last export. Returns one labelled image. Without times it shows one picture per scene."
)
_STATUS_DESC = "What is in the project, what is running and how far it is, whether the last export is current, and what to do next."
_RUN_SCRIPT_DESC = (
    "Execute trusted Python for complex IR edits in a timed subprocess. "
    "The IR version header is supplied automatically. Changes validate and commit atomically."
)
_TRIGGER_RENDER_DESC = (
    "Preview or export through the media engine. preview-chunks renders changed ranges "
    "in project seconds; final exports original media at high quality; proxy is a whole preview. "
    "Returns job_id unless wait=true or wait_sec is enough. Work continues if the connection closes. "
    "output_path also writes the finished file where you want it. "
    "graphics renders editable JSX without committing; commit_graphics publishes the checked result. "
    "Encoder selection is automatic unless cpu/gpu is specified."
)
_GET_RENDER_JOB_DESC = (
    "Read a job from make_video or trigger_render: percent, time left, result. wait_sec waits for it, so no polling is needed. "
    "include_details=true adds diagnostics and logs."
)
_CANCEL_RENDER_JOB_DESC = "Cancel a queued or running render job."


# Succinct discovery cards are transmitted on every tool-enabled turn. Full
# reference prose, defaults and the unabridged JSON schema remain on demand.
_CARDS = {
    "make_video": "Whole video from one spec: scenes, films, voice, music, sounds -> finished, checked file. Redoes only what changed.",
    "look": "See pictures now: timeline, .html scene, media file or last export. One labelled image.",
    "status": "Project contents, running work with percent, last export, next step.",
    "query_project": "Inspect the project. describe lists capabilities; describe(name) returns parameters and help.",
    "edit_project": "Use one operation or generator. propose_studio_changes stages; apply_studio_changes commits at expected_revision.",
    "run_script": "Run trusted Python on the host with a timeout; validated IR edits commit atomically.",
    "trigger_render": "Preview or export. Returns a job_id unless wait=true; use expected_revision for a pinned render.",
    "get_render_job": "Job progress and result; wait_sec waits instead of polling.",
    "cancel_render_job": "Cancel queued or running work.",
}


class QueryProjectArgs(BaseModel):
    model_config = ConfigDict(
        extra="forbid", title="query_project", description=_QUERY_PROJECT_DESC
    )
    query: Literal[
        "describe",
        "inspect_media",
        "list_assets",
        "list_builtin_sfx",
        "get_pending_notes",
        "get_style_profile",
        "analyze_narrative",
        "search_assets",
        "get_transcript_packed",
        "get_silence_gaps",
        "get_timeline_view",
        "get_authoring_view",
        "get_graphics_view",
        "get_history",
        "get_edit_proposals",
        "get_studio",
        "get_editing_context",
        "get_tracking_job",
    ]
    params: dict = {}


class EditProjectArgs(BaseModel):
    model_config = ConfigDict(
        extra="forbid", title="edit_project", description=_EDIT_PROJECT_DESC
    )
    operation: str | None = Field(default=None, min_length=1)
    params: dict = {}
    generate: Literal["sfx", "music", "visual", "silence_cuts", "remotion", "init_remotion", "write_remotion"] | None = None
    generate_params: dict = {}

    @model_validator(mode="after")
    def _one_edit_mode(self) -> EditProjectArgs:
        if bool(self.operation) == bool(self.generate):
            raise ValueError("provide exactly one of operation or generate")
        return self


class MakeVideoArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", title="make_video", description=_MAKE_VIDEO_DESC)
    spec: dict | None = Field(default=None, description=(
        "picture: file, list or .html scene. voice, music, sounds: file, list, [file, start_sec, gain_db] or "
        "{file, at, in, out, gain_db, fade_in, fade_out, label}. Also sound_dir, base_dir, output, size [w,h], fps."))
    spec_path: str | None = Field(default=None, description="JSON file with the spec; its folder is the base for relative paths.")
    output: str | None = Field(default=None, description="Where to write the finished video, for example lesson.mp4.")
    render: bool = Field(default=True, description="false: only draw scenes and update the timeline.")
    draft: bool = Field(default=False, description="Quick half-size copy for checking movement; leaves the timeline alone.")
    wait_sec: float = Field(default=50, ge=0, le=3600)

    @model_validator(mode="after")
    def _one_spec(self) -> MakeVideoArgs:
        if (self.spec is None) == (self.spec_path is None):
            raise ValueError("provide exactly one of spec or spec_path")
        return self


class LookArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", title="look", description=_LOOK_DESC)
    source: str | None = Field(default=None, description="A .html scene, a media file, 'render' (last export) or empty for the timeline.")
    at: float | list[float] | None = Field(default=None, description="Exact seconds to show.")
    start: float | None = Field(default=None, ge=0)
    end: float | None = Field(default=None, ge=0)
    frames: int | None = Field(default=None, ge=1, le=40)
    scene: str | int | None = Field(default=None, description="Scene number (from 1) or name.")
    crop: list[float] | None = Field(default=None, min_length=4, max_length=4, description="[x, y, width, height] to see a detail large.")
    sound: bool = Field(default=False, description="Add a sound level strip (films and exports).")
    size: list[int] | None = Field(default=None, min_length=2, max_length=2, description="Page size of an .html scene, default [1920, 1080].")


class StatusArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", title="status", description=_STATUS_DESC)


class RunScriptArgs(BaseModel):
    model_config = ConfigDict(
        extra="forbid", title="run_script", description=_RUN_SCRIPT_DESC
    )
    code: str
    timeout_sec: int = Field(default=30, gt=0, le=300)


class TriggerRenderArgs(BaseModel):
    model_config = ConfigDict(
        extra="forbid", title="trigger_render", description=_TRIGGER_RENDER_DESC
    )
    mode: Literal["proxy", "final", "overlay", "preview-chunks", "graphics"] = "proxy"
    expected_revision: int | None = Field(default=None, ge=0)
    graphics: dict | None = Field(default=None, description='Graphics source, duration_sec and fps; requires expected_revision.')
    encoder: Literal["gpu", "cpu"] | None = None
    wait: bool = False
    wait_sec: float | None = Field(default=None, ge=0, le=3600, description="Wait this long, then return progress if it is not finished.")
    output_path: str | None = Field(default=None, description="Also write the finished file here (proxy, final, overlay).")
    ranges: list[PreviewRange] = Field(default_factory=list)
    media: Literal["video", "audio", "both"] = "both"
    priority: Literal["interactive", "background"] = "interactive"
    quality: Literal["fast", "standard", "high", "archival"] | None = None
    profile: str | None = None
    crf: int | None = Field(default=None, ge=0, le=51)
    vb: str | None = None
    preset: str | None = None
    scale: str | None = Field(default=None, description="Size such as 1280x720 or 1080x1920. Default 1920x1080; make_video follows the picture.")
    codec: Literal["h264", "hevc", "av1"] | None = None


class GetRenderJobArgs(BaseModel):
    model_config = ConfigDict(
        extra="forbid", title="get_render_job", description=_GET_RENDER_JOB_DESC
    )
    job_id: str = Field(min_length=1)
    include_details: bool = Field(default=False, description="Include full render diagnostics and logs.")
    wait_sec: float = Field(default=0, ge=0, le=3600, description="Wait up to this long for the job to finish.")


class CancelRenderJobArgs(BaseModel):
    model_config = ConfigDict(
        extra="forbid", title="cancel_render_job", description=_CANCEL_RENDER_JOB_DESC
    )
    job_id: str = Field(min_length=1)


TOOL_REGISTRY: dict[str, type[BaseModel]] = {
    "make_video": MakeVideoArgs,
    "look": LookArgs,
    "status": StatusArgs,
    "query_project": QueryProjectArgs,
    "edit_project": EditProjectArgs,
    "run_script": RunScriptArgs,
    "trigger_render": TriggerRenderArgs,
    "get_render_job": GetRenderJobArgs,
    "cancel_render_job": CancelRenderJobArgs,
}

TOOL_DESCRIPTIONS: dict[str, str] = {
    name: (model.model_config.get("description") or "")
    for name, model in TOOL_REGISTRY.items()
}


def describe_tool(name: str) -> dict:
    """Expanded, provider-independent reference retrieved via query_project describe."""
    model = TOOL_REGISTRY[name]
    return {"status": "ok", "name": name, "documentation": TOOL_DESCRIPTIONS[name],
            "parameters": {k: v for k, v in model.model_json_schema().items() if k not in ("description", "title")}}


def build_tool_schemas() -> list[dict]:
    """Project the same registry into compact tool cards; do not remove constraints."""
    def compact(schema):
        if not isinstance(schema, dict):
            return schema
        out = {}
        for key, value in schema.items():
            if key == 'title' or (key == 'default' and value in (None, {}, [])):
                continue  # nonvalidating annotations
            if key in ('$defs', 'definitions', 'properties', 'patternProperties', 'dependentSchemas'):
                # Keys here are field/definition NAMES, even "title"/"description".
                out[key] = {field: compact(item) for field, item in value.items()}
            elif key in ('anyOf', 'allOf', 'oneOf', 'prefixItems'):
                out[key] = [compact(item) for item in value]
            elif key in ('items', 'additionalProperties', 'not', 'if', 'then', 'else', 'contains'):
                out[key] = compact(value)
            else:
                out[key] = value
        return out

    def schema(model):
        # The tool card already says what the tool is for. Field descriptions stay: they save a describe call.
        return {k: v for k, v in compact(model.model_json_schema()).items() if k != 'description'}

    return [{"name": name, "description": _CARDS[name], "input_schema": schema(model)}
            for name, model in TOOL_REGISTRY.items()]
