"""Which voices each Tiiny text-to-speech model offers, and how a chosen voice becomes a /v1/audio/speech request.

Voices are advertised to Home Assistant as "<model id>#<speaker>", so the pipeline's voice dropdown can pick both the
model and the speaker. Three speakers are special:
  @clone    your own voice, cloned from a short recording (models that clone, e.g. Qwen3-TTS Base)
  @design   a voice described in words (e.g. Qwen3-TTS VoiceDesign)
  @default  the model's own voice, sent without a speaker name

The speaker lists come from the model's /v1/capabilities when the address answers it (the Tiiny itself does), else
from what was measured on TiinyOS 0.1.38-0.1.62 (the Control Panel's gateway doesn't forward that route).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from .client import Model

CLONE, DESIGN, DEFAULT = "@clone", "@design", "@default"

# Built-in speakers measured on real devices (tiiny-studio docs/DEVICE-API.md, 2026-10/11).
KNOWN_SPEAKERS = [
    (re.compile(r"customvoice", re.I), ["aiden", "dylan", "eric", "ono_anna", "ryan", "serena", "sohee", "uncle_fu", "vivian"]),
    (re.compile(r"supertonic", re.I), ["F1", "F2", "F3", "F4", "F5", "M1", "M2", "M3", "M4", "M5"]),
    (re.compile(r"moss-tts", re.I), ["default"]),
]
_CLONES = re.compile(r"(^|[-_/])base($|[-_])|voiceclone|clone", re.I)
_DESIGNS = re.compile(r"voicedesign|design", re.I)


@dataclass
class VoiceChoice:
    """One voice as offered to Home Assistant."""

    model: str
    speaker: str

    @property
    def name(self) -> str:
        return f"{self.model}#{self.speaker}"

    @property
    def description(self) -> str:
        model = self.model.split("/")[-1]
        label = {CLONE: "Your cloned voice", DESIGN: "Your described voice", DEFAULT: "Default voice"}.get(
            self.speaker, self.speaker.replace("_", " ").title()
        )
        return f"{label} ({model})"


def speakers_for(model: Model, caps: Optional[dict], has_clone: bool, has_design: bool) -> list[str]:
    """The speakers to offer for one model."""
    out: list[str] = []
    if caps:
        if caps.get("support_custom_voice"):
            out += [str(s) for s in caps.get("supported_speakers") or []]
        if caps.get("support_voice_clone") and has_clone:
            out.append(CLONE)
        if caps.get("support_voice_design") and has_design:
            out.append(DESIGN)
        return out or [DEFAULT]
    for pattern, speakers in KNOWN_SPEAKERS:
        if pattern.search(model.id):
            return list(speakers)
    if _DESIGNS.search(model.id):
        return [DESIGN] if has_design else []
    if _CLONES.search(model.id):
        return [CLONE] if has_clone else []
    return [DEFAULT]


def parse(name: Optional[str], speaker: Optional[str], default_model: str) -> tuple[str, str]:
    """(model, speaker) from a Wyoming voice name such as "Qwen/Qwen3-TTS-CustomVoice#vivian" or just "vivian"."""
    name = (name or "").strip()
    if "#" in name:
        model, _, spk = name.partition("#")
        return model or default_model, (speaker or spk or DEFAULT)
    if name:
        return default_model, speaker or name
    return default_model, speaker or ""
