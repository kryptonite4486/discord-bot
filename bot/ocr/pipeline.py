"""OCR for game screenshots via an OpenAI-compatible vision model."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from bot.config import LEADERBOARD_DATASETS, MEMBER_CARD_DATASETS

log = logging.getLogger(__name__)

# Keep in sync with bot.config.DATASET_KINDS.
DatasetKind = Literal["versus", "tech", "general", "arena", "kills"]

# Starts each warning about a row whose value was refused.
NOT_SAVED = "Not saved: "


@dataclass
class ExtractedMetric:
    # The name as read on screen; name matching maps it to a stored player.
    player_name: str
    metric_type: str
    value: float
    # Roster prompt only (OCR_ROSTER_HINTS): the model's raw read, None when
    # the reply had no separate read (player_name then holds the model's
    # pick), and the known member the model says this row is, if any.
    read_name: str | None = None
    model_match: str | None = None


@dataclass
class OCRResult:
    kind: str
    metrics: list[ExtractedMetric]
    raw_text: str
    warnings: list[str]


@dataclass(frozen=True)
class VisionOCR:
    """Connection settings for the vision model server (e.g. oMLX)."""

    base_url: str
    model: str
    api_key: str = ""
    timeout: float = 120.0

    @property
    def label(self) -> str:
        return f"vision/{self.model}"


def relabel_member_cards(
    metrics: list[ExtractedMetric], kind: str
) -> list[ExtractedMetric]:
    """Map member-card rows (HQLevel + Power) to the metrics ``kind`` stores."""
    if kind == "general":
        return metrics
    power_metric = MEMBER_CARD_DATASETS[kind]
    return [
        replace(m, metric_type=power_metric) for m in metrics if m.metric_type == "Power"
    ]


def extract_metrics_from_image(
    image_path: Path | str,
    *,
    kind: DatasetKind,
    ocr: VisionOCR,
    source_name: str | None = None,
    roster: Sequence[str] | None = None,
) -> OCRResult:
    """
    Run vision OCR and parse into WeeklyMetrics-ready rows.

    kind:
      - versus -> VersusPoints
      - tech -> TechContribution
      - general -> HQLevel + Power
      - kills -> Kills (leaderboard-style values)
      - arena -> ArenaPower (member cards, same layout as general)

    Screens of the same layout are indistinguishable (general vs arena), so
    the caller must always say which one a screenshot is.

    ``roster``: the channel's known players to put in the prompt
    (OCR_ROSTER_HINTS); None or empty sends the plain prompt.
    """
    if kind not in LEADERBOARD_DATASETS and kind not in MEMBER_CARD_DATASETS:
        raise ValueError(f"Unknown dataset kind: {kind!r}")

    # Lazy import avoids circular dependency with bot.ocr.vision
    from bot.ocr.vision import VisionOCRError, VisionReplyError, extract_metrics_via_vision
    from bot.utils.health import record_ocr_call, short_reason

    log.info("Vision OCR model=%s kind=%s", ocr.model, kind)
    try:
        result = extract_metrics_via_vision(
            image_path,
            kind=kind,
            base_url=ocr.base_url,
            model=ocr.model,
            api_key=ocr.api_key,
            timeout=ocr.timeout,
            source_name=source_name,
            roster=roster,
        )
    except VisionReplyError:
        # The server answered; the reply was unreadable. That's the image or
        # the model, not an outage.
        record_ocr_call(True)
        raise
    except VisionOCRError as exc:
        # Unreachable, server error, auth or unknown model, after retries.
        record_ocr_call(False, short_reason(exc))
        raise
    record_ocr_call(True)
    return result
