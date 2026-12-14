"""
services.reasoner.reasoner
============================
LLM Reasoner — produces grounded natural-language explanations and flight operations
guidance from FusionDecision evidence using OpenAI Structured Outputs (Phase 4).

Design rules (ADR-0002):
  • The LLM explains; it does NOT decide severity (fusion engine decides).
  • Output strictly adheres to ReasonerOutputSchema via OpenAI response parsing.
  • The verifier (services.verifier) checks every output for evidence grounding.
  • Fallback to deterministic mock reasoner on missing credentials, timeouts,
    rate limits, or API errors without corrupting pipeline execution.

Owner:   SENTINEL Core Team
Tier:    3 (Task T3.2 / Phase 4)
Status:  complete — production-ready OpenAI reasoner with robust fallback and audit telemetry.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from jsonschema import validate

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - optional runtime convenience

    def load_dotenv(*_args: Any, **_kwargs: Any) -> bool:
        return False


from libs.common.helpers import utc_now
from libs.contracts import Explanation, FusionDecision, Severity
from services.reasoner.schemas import (
    EXPLANATION_JSON_SCHEMA,
    ReasonerExecutionMetadata,
    ReasonerOutputSchema,
)

try:
    from openai import OpenAI
except ImportError:
    OpenAI = None  # type: ignore[assignment, misc]

logger = logging.getLogger("sentinel.reasoner")

PROMPTS_DIR = Path("services/reasoner/prompts")
DEFAULT_PROMPT_VERSION = "v1.0.0"
DEFAULT_OPENAI_MODEL = "gpt-4o-mini"
DEFAULT_TIMEOUT_SECONDS = 15.0


def get_openai_config() -> dict[str, Any]:
    """
    Read LLM configuration (Groq or OpenAI) safely from project-root .env and system environment.
    Credentials remain strictly backend-only.
    """
    # Load from root .env if present
    root_env = Path(__file__).resolve().parent.parent.parent / ".env"
    if root_env.is_file():
        load_dotenv(dotenv_path=root_env, override=True)
    else:
        load_dotenv(override=True)

    llm_provider = os.getenv("LLM_PROVIDER", "").lower().strip()
    groq_key = os.getenv("GROQ_API_KEY", "").strip() or None
    openai_key = os.getenv("OPENAI_API_KEY", "").strip() or None

    # Priority logic:
    # 1. If LLM_PROVIDER is explicitly set, obey it
    # 2. If GROQ_API_KEY is present, default to Groq (free fast API)
    # 3. Otherwise fall back to standard OpenAI
    if llm_provider == "groq" or (groq_key and llm_provider != "openai"):
        provider = "groq"
        api_key = groq_key
        base_url = os.getenv("GROQ_BASE_URL", "https://api.groq.com/openai/v1").strip()
        default_model = "llama-3.3-70b-versatile"
        model = os.getenv("GROQ_MODEL", default_model).strip()
    else:
        provider = "openai"
        api_key = openai_key
        base_url = os.getenv("OPENAI_BASE_URL", "").strip() or None
        model = os.getenv("OPENAI_MODEL", DEFAULT_OPENAI_MODEL).strip()

    timeout = float(os.getenv("OPENAI_TIMEOUT_SECONDS", str(DEFAULT_TIMEOUT_SECONDS)))
    temperature = float(os.getenv("OPENAI_TEMPERATURE", "0.0"))
    max_retries = int(os.getenv("OPENAI_MAX_RETRIES", "2"))

    return {
        "provider": provider,
        "api_key": api_key,
        "base_url": base_url,
        "model": model,
        "timeout": timeout,
        "temperature": temperature,
        "max_retries": max_retries,
    }


def load_prompt_template(version: str = DEFAULT_PROMPT_VERSION) -> str:
    """
    Load a versioned prompt template from disk with fallback to explain.txt.
    """
    version_file = PROMPTS_DIR / f"explain_{version}.txt"
    if version_file.is_file():
        return version_file.read_text(encoding="utf-8")

    default_file = PROMPTS_DIR / "explain.txt"
    if default_file.is_file():
        return default_file.read_text(encoding="utf-8")

    return (
        "You are Sentinel telemetry health analyst.\n"
        "Explain the detected anomaly using only the evidence provided.\n"
        "EVIDENCE: {{FUSION_DECISION_JSON}}\n"
    )


def mock_generate_explanation(
    decision: FusionDecision,
    prompt_version: str = DEFAULT_PROMPT_VERSION,
    llm_model: str = "mock-reasoner",
    inject_hallucination: bool = False,
) -> Explanation:
    """
    Deterministic grounded mock generator for offline CI, testing, and fallback.
    Produces valid Explanation contracts without making external API calls.
    """
    # Collect cited channels from evidence
    cited_channels: list[str] = []
    for op in decision.opinions:
        cited_channels.extend(op.responsible_channels)

    # Deduplicate while preserving order
    cited_channels = list(dict.fromkeys(cited_channels))
    cited_severity = decision.severity

    if inject_hallucination:
        # Deliberately cite an ungrounded channel and wrong severity for testing verifier
        cited_channels.append("UNGROUNDED_GHOST_CHANNEL_999")
        cited_severity = (
            Severity.CRITICAL if decision.severity != Severity.CRITICAL else Severity.NOMINAL
        )
        text = (
            f"[HALLUCINATED] Anomaly detected on channel {cited_channels[-1]} "
            f"with severity {cited_severity.value}."
        )
    elif not decision.is_anomalous:
        text = (
            f"Spacecraft telemetry health is nominal. All {len(decision.opinions)} "
            f"subsystems are operating within established tolerance thresholds under "
            f"rule '{decision.fusion_rule_applied}'."
        )
    else:
        channels_str = ", ".join(cited_channels) if cited_channels else "system-level indicators"
        attrib_str = (
            f"Subsystem '{decision.attributed_subsystem.value}'"
            if decision.attributed_subsystem
            else "Satellite fleet"
        )
        text = (
            f"{attrib_str} flagged an anomaly with severity {decision.severity.value}. "
            f"Telemetry evidence observed on channel(s): {channels_str}. "
            f"Fusion rule '{decision.fusion_rule_applied}' applied."
        )

    # Verify that mock output adheres to the JSON schema
    payload: dict[str, Any] = {
        "text": text,
        "cited_channels": cited_channels,
        "cited_severity": cited_severity.value,
    }
    validate(instance=payload, schema=EXPLANATION_JSON_SCHEMA)

    return Explanation(
        decision_id=decision.decision_id,
        text=text,
        cited_channels=cited_channels,
        cited_severity=cited_severity,
        prompt_version=prompt_version,
        llm_model=llm_model,
        created_at=utc_now(),
    )


def openai_generate_explanation(
    decision: FusionDecision,
    prompt_version: str = DEFAULT_PROMPT_VERSION,
    llm_model: str = DEFAULT_OPENAI_MODEL,
    api_key: str | None = None,
    base_url: str | None = None,
    provider: str = "openai",
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    temperature: float = 0.0,
    max_retries: int = 2,
) -> tuple[Explanation, ReasonerExecutionMetadata]:
    """
    Invoke OpenAI or Groq with structured outputs enforcing strict evidence grounding.
    """
    if OpenAI is None:
        raise RuntimeError("OpenAI SDK is not installed or available.")

    start_time = time.perf_counter()
    client = OpenAI(
        api_key=api_key,
        base_url=base_url,
        timeout=timeout,
        max_retries=max_retries,
    )

    template = load_prompt_template(prompt_version)
    evidence = decision.evidence_summary()
    evidence_json = json.dumps(evidence, indent=2)

    prompt_content = (
        template.replace("{{FUSION_DECISION_JSON}}", evidence_json)
        .replace("{{EVIDENCE_JSON}}", evidence_json)
        .replace("{{FUSED_SEVERITY}}", decision.severity.value)
    )

    system_instruction = (
        "You are SENTINEL's Satellite Telemetry Health & Anomaly Reasoner. "
        "Strictly adhere to the provided evidence. You must cite ONLY responsible channels "
        f"and cited_severity must strictly match '{decision.severity.value}'. "
        "Provide factual supporting evidence and actionable operational recommendations."
    )

    parsed: ReasonerOutputSchema | None = None
    response_id: str | None = None
    token_usage = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}

    # Groq or custom base URL uses JSON Object Mode for maximum model compatibility
    if provider == "groq" or (base_url and "groq" in base_url):
        schema_dict = ReasonerOutputSchema.model_json_schema()
        json_instruction = (
            f"{system_instruction}\n"
            f"You MUST output valid JSON strictly conforming to this schema:\n"
            f"{json.dumps(schema_dict)}"
        )
        raw_completion = client.chat.completions.create(
            model=llm_model,
            messages=[
                {"role": "system", "content": json_instruction},
                {"role": "user", "content": prompt_content},
            ],
            response_format={"type": "json_object"},
            temperature=temperature,
        )
        content_str = raw_completion.choices[0].message.content or "{}"
        parsed = ReasonerOutputSchema.model_validate_json(content_str)
        response_id = getattr(raw_completion, "id", None)
        if getattr(raw_completion, "usage", None):
            token_usage = {
                "input_tokens": raw_completion.usage.prompt_tokens,
                "output_tokens": raw_completion.usage.completion_tokens,
                "total_tokens": raw_completion.usage.total_tokens,
            }
    else:
        # OpenAI standard beta parse structured output
        completion = client.beta.chat.completions.parse(
            model=llm_model,
            messages=[
                {"role": "system", "content": system_instruction},
                {"role": "user", "content": prompt_content},
            ],
            response_format=ReasonerOutputSchema,
            temperature=temperature,
        )
        parsed = completion.choices[0].message.parsed  # type: ignore[assignment]
        response_id = getattr(completion, "id", None)
        if getattr(completion, "usage", None):
            token_usage = {
                "input_tokens": completion.usage.prompt_tokens,
                "output_tokens": completion.usage.completion_tokens,
                "total_tokens": completion.usage.total_tokens,
            }

    latency_ms = (time.perf_counter() - start_time) * 1000.0
    if parsed is None:
        raise ValueError("Structured output parsing returned None.")

    # Guardrail: strict grounding enforcement on severity and channels
    severity_val = parsed.cited_severity.lower().strip()
    try:
        parsed_sev = Severity(severity_val)
    except ValueError:
        parsed_sev = decision.severity

    # Grounding guardrail: cited severity MUST strictly match fused decision severity
    cited_sev = decision.severity if parsed_sev != decision.severity else parsed_sev

    # Enforce evidence grounding: channels must be in responsible_channels
    allowed_channels: set[str] = set()
    for op in decision.opinions:
        allowed_channels.update(op.responsible_channels)
    grounded_channels = [ch for ch in parsed.cited_channels if ch in allowed_channels]

    # Format composite explanation text
    text_blocks = [parsed.summary]
    if parsed.supporting_evidence:
        text_blocks.append(
            "\nSupporting Evidence:\n" + "\n".join(f"• {e}" for e in parsed.supporting_evidence)
        )
    if parsed.recommendations:
        text_blocks.append(
            "\nOperational Recommendations:\n" + "\n".join(f"→ {r}" for r in parsed.recommendations)
        )

    composite_text = "\n".join(text_blocks)

    explanation = Explanation(
        decision_id=decision.decision_id,
        text=composite_text,
        cited_channels=grounded_channels,
        cited_severity=cited_sev,
        prompt_version=prompt_version,
        llm_model=llm_model,
        created_at=utc_now(),
    )

    metadata = ReasonerExecutionMetadata(
        provider=provider,
        model=llm_model,
        prompt_version=prompt_version,
        response_id=response_id,
        latency_ms=round(latency_ms, 2),
        token_usage=token_usage,
        is_fallback=False,
        fallback_reason=None,
        summary=parsed.summary,
        supporting_evidence=parsed.supporting_evidence,
        recommendations=parsed.recommendations,
    )

    return explanation, metadata


def generate_explanation_with_metadata(
    decision: FusionDecision,
    prompt_version: str = DEFAULT_PROMPT_VERSION,
    llm_model: str | None = None,
    inject_hallucination: bool = False,
    api_key: str | None = None,
) -> tuple[Explanation, ReasonerExecutionMetadata]:
    """
    Primary reasoner entry point returning both the validated Explanation contract
    and comprehensive execution metadata.
    """
    config = get_openai_config()
    active_key = api_key if api_key is not None else config["api_key"]
    model_name = llm_model or config["model"]

    # During pytest runs, prevent background test loops from exhausting external API quota unless explicitly provided
    if (
        os.environ.get("PYTEST_CURRENT_TEST")
        and api_key is None
        and not os.environ.get("RUN_LIVE_LLM_TESTS")
    ):
        active_key = None

    # Explicit offline mock requested
    if model_name == "mock-reasoner" or inject_hallucination:
        start_time = time.perf_counter()
        expl = mock_generate_explanation(
            decision=decision,
            prompt_version=prompt_version,
            llm_model="mock-reasoner",
            inject_hallucination=inject_hallucination,
        )
        latency_ms = (time.perf_counter() - start_time) * 1000.0

        meta = ReasonerExecutionMetadata(
            provider="mock",
            model="mock-reasoner",
            prompt_version=prompt_version,
            response_id=None,
            latency_ms=round(latency_ms, 2),
            token_usage={"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
            is_fallback=False,
            fallback_reason=None,
            summary=expl.text,
            supporting_evidence=[
                f"Specialist '{op.subsystem.value}' anomaly score: {op.anomaly_score:.2f} (threshold: {op.threshold_used:.2f})"
                for op in decision.opinions
            ],
            recommendations=[
                "Maintain standard telemetry monitoring corridor."
                if decision.severity == Severity.NOMINAL
                else f"Review telemetry parameters for subsystem '{decision.attributed_subsystem.value if decision.attributed_subsystem else 'active'}'."
            ],
        )
        return expl, meta

    active_provider = config.get("provider", "openai")
    base_url = config.get("base_url")

    # If caller explicitly provided an api_key (e.g. In unit tests), align provider with model
    if api_key is not None:
        if "llama" in model_name.lower() or "groq" in model_name.lower():
            active_provider = "groq"
            base_url = "https://api.groq.com/openai/v1"
        else:
            active_provider = "openai"
            base_url = None

    # If no API key configured, cleanly activate deterministic fallback
    if not active_key:
        logger.info(
            f"{active_provider.upper()}_API_KEY not configured. Falling back to deterministic reasoner."
        )
        start_time = time.perf_counter()
        expl = mock_generate_explanation(
            decision=decision,
            prompt_version=prompt_version,
            llm_model=f"{model_name}-fallback",
            inject_hallucination=False,
        )
        latency_ms = (time.perf_counter() - start_time) * 1000.0

        meta = ReasonerExecutionMetadata(
            provider="mock-reasoner",
            model=f"{model_name}-fallback",
            prompt_version=prompt_version,
            response_id=None,
            latency_ms=round(latency_ms, 2),
            token_usage={"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
            is_fallback=True,
            fallback_reason=f"{active_provider.upper()}_API_KEY not configured in .env",
            summary=expl.text,
            supporting_evidence=[
                f"Specialist '{op.subsystem.value}' score {op.anomaly_score:.2f} under rule '{decision.fusion_rule_applied}'"
                for op in decision.opinions
            ],
            recommendations=[
                "Continue automated corridor monitoring."
                if decision.severity == Severity.NOMINAL
                else f"Execute containment procedures for {decision.attributed_subsystem.value if decision.attributed_subsystem else 'system'}."
            ],
        )
        return expl, meta

    # Adaptive LLM reasoning (ADR-0002 cost & latency optimization):
    # If telemetry health is NOMINAL, bypass the LLM network call and return an instant
    # deterministic synthesis. If ANOMALOUS, invoke the LLM for deep root-cause reasoning.
    adaptive_mode = os.getenv("LLM_ADAPTIVE_MODE", "true").lower().strip() in ("true", "1", "yes")
    force_llm = os.getenv("FORCE_LLM_ON_NOMINAL", "false").lower().strip() in ("true", "1", "yes")

    if adaptive_mode and not force_llm and decision.severity == Severity.NOMINAL:
        start_time = time.perf_counter()
        expl = mock_generate_explanation(
            decision=decision,
            prompt_version=prompt_version,
            llm_model=f"{model_name}",
            inject_hallucination=False,
        )
        latency_ms = (time.perf_counter() - start_time) * 1000.0

        meta = ReasonerExecutionMetadata(
            provider=active_provider,
            model=f"{model_name} (adaptive)",
            prompt_version=prompt_version,
            response_id=None,
            latency_ms=round(latency_ms, 2),
            token_usage={"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
            is_fallback=False,
            fallback_reason=None,
            summary=expl.text,
            supporting_evidence=[
                f"Specialist '{op.subsystem.value}' anomaly score: {op.anomaly_score:.2f} (threshold: {op.threshold_used:.2f})"
                for op in decision.opinions
            ],
            recommendations=[
                "Maintain standard telemetry monitoring corridor.",
                "Spacecraft systems in steady orbital equilibrium.",
            ],
        )
        return expl, meta

    # Live API invocation with structured exception handling
    try:
        return openai_generate_explanation(
            decision=decision,
            prompt_version=prompt_version,
            llm_model=model_name,
            api_key=active_key,
            base_url=base_url,
            provider=active_provider,
            timeout=config["timeout"],
            temperature=config["temperature"],
            max_retries=config["max_retries"],
        )
    except Exception as e:
        logger.warning(
            f"{active_provider.capitalize()} reasoner call failed ({type(e).__name__}: {e}). Engaging deterministic fallback."
        )
        start_time = time.perf_counter()
        expl = mock_generate_explanation(
            decision=decision,
            prompt_version=prompt_version,
            llm_model=f"{model_name}-fallback",
            inject_hallucination=False,
        )
        latency_ms = (time.perf_counter() - start_time) * 1000.0

        meta = ReasonerExecutionMetadata(
            provider="mock-reasoner",
            model=f"{model_name}-fallback",
            prompt_version=prompt_version,
            response_id=None,
            latency_ms=round(latency_ms, 2),
            token_usage={"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
            is_fallback=True,
            fallback_reason=f"{type(e).__name__}: {e}",
            summary=expl.text,
            supporting_evidence=[
                f"Subsystem '{op.subsystem.value}' evaluated at score {op.anomaly_score:.2f}"
                for op in decision.opinions
            ],
            recommendations=[
                "Maintain baseline telemetry reception."
                if decision.severity == Severity.NOMINAL
                else f"Verify backup operational limits for {decision.attributed_subsystem.value if decision.attributed_subsystem else 'spacecraft'}."
            ],
        )
        return expl, meta


def generate_explanation(
    decision: FusionDecision,
    prompt_version: str = DEFAULT_PROMPT_VERSION,
    llm_model: str | None = None,
    inject_hallucination: bool = False,
    api_key: str | None = None,
) -> Explanation:
    """
    Standard reasoner entry point returning the validated Explanation contract.
    Maintains 100% backward compatibility with all pipeline callers and test suites.
    """
    explanation, _ = generate_explanation_with_metadata(
        decision=decision,
        prompt_version=prompt_version,
        llm_model=llm_model,
        inject_hallucination=inject_hallucination,
        api_key=api_key,
    )
    return explanation
