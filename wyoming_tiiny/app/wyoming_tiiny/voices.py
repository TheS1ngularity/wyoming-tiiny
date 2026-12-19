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

# Built-in speakers measured on real devices (tiiny-studio docs/DEVICE-API.md and tiiny-api-notes docs/VOICES.md,
# 2026-10/11). These two models need a speaker: without one VibeVoice plays music.
_KOKORO = (
    "af_alloy af_aoede af_bella af_heart af_jessica af_kore af_nicole af_nova af_river af_sarah af_sky am_adam "
    "am_echo am_eric am_fenrir am_liam am_michael am_onyx am_puck am_santa bf_alice bf_emma bf_isabella bf_lily "
    "bm_daniel bm_fable bm_george bm_lewis ef_dora em_alex em_santa ff_siwis hf_alpha hf_beta hm_omega hm_psi if_sara "
    "im_nicola pf_dora pm_alex pm_santa"
).split()
_VIBEVOICE = (
    "de-Spk0_man de-Spk1_woman de-Spk2_woman de-Spk3_man de-Spk4_woman de-Spk5_man de-Spk6_man en-Breeze_woman "
    "en-Brutalon_man en-Carter_man en-Clarion_man en-Clarissa_woman en-Davis_man en-Emma_woman en-Frank_man "
    "en-Grace_woman en-Gravitar_man en-Gravus_man en-MechCorsair_man en-Mike_man en-Oldenheart_man en-Silkvox_man "
    "en-Snarkling_woman en-Soother_woman fr-Spk0_man fr-Spk1_woman fr-Spk2_man fr-Spk3_woman fr-Spk4_woman "
    "fr-Spk5_man in-Samuel_man it-Spk0_woman it-Spk1_man jp-Spk0_man jp-Spk1_woman jp-Spk2_woman jp-Spk3_woman "
    "jp-Spk4_woman jp-Spk5_man kr-Spk0_woman kr-Spk1_man kr-Spk2_woman kr-Spk3_man nl-Spk0_man nl-Spk1_woman "
    "pl-Spk0_man pl-Spk1_woman pl-Spk2_man pl-Spk3_woman pt-Spk0_woman pt-Spk1_man pt-Spk2_woman pt-Spk3_man "
    "pt-Spk4_man pt-Spk5_woman sp-Spk0_woman sp-Spk1_man sp-Spk2_woman sp-Spk3_man sp-Spk4_woman sp-Spk5_man"
).split()
KNOWN_SPEAKERS = [
    (re.compile(r"customvoice", re.I), ["aiden", "dylan", "eric", "ono_anna", "ryan", "serena", "sohee", "uncle_fu", "vivian"]),
    (re.compile(r"supertonic", re.I), ["F1", "F2", "F3", "F4", "F5", "M1", "M2", "M3", "M4", "M5"]),
    (re.compile(r"moss-tts", re.I), ["default"]),
    (re.compile(r"kokoro", re.I), _KOKORO),
    (re.compile(r"vibevoice", re.I), _VIBEVOICE),
]
_CLONES = re.compile(r"(^|[-_/])base($|[-_])|voiceclone|clone", re.I)
# OmniVoice has no built-in speakers: it only speaks from a description.
_DESIGNS = re.compile(r"voicedesign|design|omnivoice", re.I)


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
