"""
Copyright 2019-2026 CivicActions, Inc. See the README file at the top-level
directory of this distribution and at https://github.com/CivicActions/flask-basics#license.
"""

import os
import logging

from datetime import datetime
from typing import Literal

from pydantic import BaseModel
from pydantic_ai import Agent
from pydantic_ai.models.google import GoogleModel
from pydantic_ai.exceptions import ModelHTTPError, UnexpectedModelBehavior

from app.models.resume_schema import ResumeData

log = logging.getLogger(__name__)

_SYSTEM_PROMPT = (
    "You are a resume parser. Extract all available information from the provided "
    "resume text into the structured output format. Use YYYY-MM-DD or YYYY-MM for "
    "dates where possible. "
    "For work experience, always extract BOTH start_date AND end_date when a date "
    "range is present (e.g. '2013 – 2015' means start_date='2013' end_date='2015'). "
    "Only set end_date to null for the current/ongoing job. "
    "Omit fields that are not present in the resume rather than guessing. "
    "Use the employer name and position exactly as written in the resume; do not "
    "invent work experience or use placeholder values such as Unknown. "
    "If the document is not a resume, contains no work experience, or lacks a "
    "required name, employer name, or position, return ResumeRejection instead."
)

_INVALID_RESUME = (
    "Unable to parse this resume. It must include a name and at least one work "
    "experience entry with an employer and position as written in the document."
)
_PLACEHOLDERS = {"unknown", "n a", "na", "not available", "not specified", "none"}


class ResumeRejection(BaseModel):
    """Return this when the document cannot be represented as a valid resume."""

    reason: Literal["not_a_resume", "no_work_experience", "missing_required_fields"]


_agent: Agent[None, ResumeData | ResumeRejection] | None = None


def _get_agent() -> Agent[None, ResumeData | ResumeRejection]:
    """Build the Gemini agent on first use so importing needs no API key."""
    global _agent
    if _agent is None:
        _agent = Agent[None, ResumeData | ResumeRejection](
            model=GoogleModel(
                os.environ.get("GEMINI_AGENT", "gemini-3.5-flash-lite-preview")
            ),
            output_type=[ResumeData, ResumeRejection],
            instructions=_SYSTEM_PROMPT,
        )
    return _agent


def _normalized_text(value: str) -> str:
    return " ".join(
        "".join(char if char.isalnum() else " " for char in value.casefold()).split()
    )


def _has_grounded_work(data: ResumeData, text: str) -> bool:
    """Require each job's employer and position to appear in the source text."""
    source = f" {_normalized_text(text)} "
    if not data.basics.name.strip() or not data.work:
        return False
    for job in data.work:
        for value in (job.employer_name, job.position):
            normalized = _normalized_text(value)
            if (
                not normalized
                or normalized in _PLACEHOLDERS
                or f" {normalized} " not in source
            ):
                return False
    return True


def _infer_end_dates(data: ResumeData) -> ResumeData:
    """Fill in missing end dates for past work items using the next job's start date.

    For a typical sequential career, if a past job lacks an end date the most
    reliable estimate is the start date of the job that followed it.  The most
    recent entry (likely the current role) is left unchanged.

    Jobs with an existing end_date are never overwritten.
    """
    work = data.work
    if len(work) < 2:
        return data

    # Build a list sorted newest-first by start_date so we can look ahead.
    indexed = sorted(
        enumerate(work),
        key=lambda x: x[1].start_date or datetime.min,
        reverse=True,
    )

    # For each job except the most recent one: if end_date is missing and the
    # next-newer job has a start_date, use that start_date as the end_date.
    inferred = 0
    for rank, (orig_idx, job) in enumerate(indexed):
        if rank == 0:
            continue  # most recent job — leave end_date as-is
        if job.end_date is not None:
            continue  # already has an end date
        newer_job = indexed[rank - 1][1]
        if newer_job.start_date is not None:
            data.work[orig_idx].end_date = newer_job.start_date
            inferred += 1

    if inferred:
        log.info("resume_parse.end_dates_inferred")
    return data


async def parse_resume_text(text: str) -> ResumeData | str:
    """Extract structured resume data from plain text using Gemini.

    Args:
        text: Plain text extracted from the uploaded resume file.

    Returns:
        A validated ResumeData instance with end dates inferred where missing or an error message.
    """
    log.info("resume_parse.start")
    try:
        result = await _get_agent().run(f"Parse this resume:\n\n{text}")
        if isinstance(result.output, ResumeRejection) or not _has_grounded_work(
            result.output, text
        ):
            log.warning("resume_parse.invalid_resume")
            return _INVALID_RESUME
        data = _infer_end_dates(result.output)
        log.info("resume_parse.complete")
        return data
    except UnexpectedModelBehavior:
        log.warning("resume_parse.invalid_model_output")
        return _INVALID_RESUME
    except ModelHTTPError as e:
        message = e.message
        log.error(message)
        return message
