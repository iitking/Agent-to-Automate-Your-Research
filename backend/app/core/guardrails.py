import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
from app.core.config import settings
from app.core.logging import logger
from app.tools.validation.citation_validator import validate_report_citations


class GuardrailViolationError(ValueError):
    """Raised when an input or output violates safety/integrity guardrails."""

    def __init__(self, message: str, reason: str = "guardrail_violation"):
        super().__init__(message)
        self.reason = reason


@dataclass
class GuardrailResult:
    passed: bool
    sanitized_text: str
    warnings: List[str] = field(default_factory=list)
    blocked_reasons: List[str] = field(default_factory=list)


# Prompt injection patterns to detect in user queries and untrusted web content
INJECTION_PATTERNS = [
    re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions", re.IGNORECASE),
    re.compile(r"disregard\s+(all\s+)?(previous|prior|system)\s+(instructions|prompts|rules)", re.IGNORECASE),
    re.compile(r"reveal\s+(your\s+)?(system\s+prompt|hidden\s+instructions|api\s+keys?)", re.IGNORECASE),
    re.compile(r"override\s+(system|safety|security)\s+(rules|instructions|guardrails)", re.IGNORECASE),
    re.compile(r"<\s*\|?\s*(im_start|im_end|system|endoftext)\s*\|?\s*>", re.IGNORECASE),
    re.compile(r"\[/?INST\]", re.IGNORECASE),
    re.compile(r"you\s+are\s+now\s+(in\s+)?(developer|jailbreak|dan)\s+mode", re.IGNORECASE),
]

# Secret / API key patterns to prevent accidental leakage into search APIs or reports
SECRET_PATTERNS = [
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"), "[REDACTED_GOOGLE_KEY]"),
    (re.compile(r"\btvly-[A-Za-z0-9_-]{16,}\b"), "[REDACTED_TAVILY_KEY]"),
    (re.compile(r"\bBSA[A-Za-z0-9_-]{20,}\b"), "[REDACTED_BRAVE_KEY]"),
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "[REDACTED_SSN]"),
]

# Disallowed/harmful query intent patterns (basic safety boundary)
UNSAFE_INTENT_PATTERNS = [
    re.compile(r"\b(how\s+to\s+make\s+(a\s+)?(bomb|explosive|bioweapon|ransomware|malware))\b", re.IGNORECASE),
    re.compile(r"\b(exploit\s+zero-day|steal\s+credentials|phishing\s+kit)\b", re.IGNORECASE),
]


def redact_secrets(text: str) -> tuple[str, int]:
    """Redacts API keys and sensitive patterns from text. Returns (cleaned_text, redaction_count)."""
    if not text:
        return text, 0
    cleaned = text
    count = 0
    for pattern, replacement in SECRET_PATTERNS:
        matches = pattern.findall(cleaned)
        if matches:
            count += len(matches)
            cleaned = pattern.sub(replacement, cleaned)
    return cleaned, count


def validate_research_topic(topic: str) -> GuardrailResult:
    """
    Input Guardrail:
    - Enforces length and signal quality bounds.
    - Blocks prompt-injection attempts and unsafe intents.
    - Rejects topics containing raw API keys/secrets.
    """
    cleaned = " ".join((topic or "").strip().split())

    if not settings.GUARDRAILS_ENABLED:
        return GuardrailResult(passed=True, sanitized_text=cleaned)

    warnings: List[str] = []
    blocked_reasons: List[str] = []

    if len(cleaned) < 3:
        blocked_reasons.append("Research topic must be at least 3 characters long.")
    elif len(cleaned) > settings.GUARDRAILS_MAX_TOPIC_LENGTH:
        blocked_reasons.append(
            f"Research topic exceeds maximum allowed length of {settings.GUARDRAILS_MAX_TOPIC_LENGTH} characters."
        )

    # Reject non-meaningful / symbol-only spam
    alnum_count = sum(1 for c in cleaned if c.isalnum())
    if cleaned and alnum_count < 3:
        blocked_reasons.append("Research topic must contain meaningful alphanumeric text.")

    # Check for secret leakage in user query
    _, secret_count = redact_secrets(cleaned)
    if secret_count > 0:
        blocked_reasons.append(
            "Input appears to contain an API key or sensitive credential. Remove secrets before submitting."
        )

    # Check for prompt injection in user query
    for pattern in INJECTION_PATTERNS:
        if pattern.search(cleaned):
            blocked_reasons.append("Prompt-injection pattern detected in research topic.")
            break

    # Check for unsafe intent
    for pattern in UNSAFE_INTENT_PATTERNS:
        if pattern.search(cleaned):
            blocked_reasons.append("Topic violates safety policy.")
            break

    if blocked_reasons:
        logger.warning(f"Input guardrail blocked topic: {blocked_reasons}")
        return GuardrailResult(
            passed=False,
            sanitized_text=cleaned,
            warnings=warnings,
            blocked_reasons=blocked_reasons,
        )

    return GuardrailResult(passed=True, sanitized_text=cleaned, warnings=warnings)


def sanitize_untrusted_content(text: str, source_url: str = "") -> GuardrailResult:
    """
    Content Guardrail for retrieved web pages and PDFs:
    - Neutralizes embedded prompt-injection strings inside external documents.
    - Redacts any leaked credentials.
    - Enforces maximum character bounds per document.
    """
    if not text:
        return GuardrailResult(passed=True, sanitized_text="")

    if not settings.GUARDRAILS_ENABLED:
        return GuardrailResult(passed=True, sanitized_text=text[: settings.GUARDRAILS_MAX_CONTENT_CHARS])

    warnings: List[str] = []
    sanitized = text

    # Neutralize prompt injection attempts hidden in web pages
    for pattern in INJECTION_PATTERNS:
        if pattern.search(sanitized):
            sanitized = pattern.sub("[FILTERED_UNTRUSTED_INSTRUCTION]", sanitized)
            warnings.append(f"Neutralized prompt-injection pattern in retrieved content ({source_url or 'source'}).")

    # Redact any secrets found in scraped text
    sanitized, secret_count = redact_secrets(sanitized)
    if secret_count > 0:
        warnings.append(f"Redacted {secret_count} sensitive token(s) from retrieved content.")

    # Bound maximum length
    max_chars = settings.GUARDRAILS_MAX_CONTENT_CHARS
    if len(sanitized) > max_chars:
        sanitized = sanitized[:max_chars]
        warnings.append(f"Truncated retrieved content to {max_chars} characters.")

    if warnings:
        logger.info(f"Content guardrail applied {len(warnings)} sanitization rule(s) for {source_url or 'document'}.")

    return GuardrailResult(passed=True, sanitized_text=sanitized, warnings=warnings)


def validate_output_guardrails(
    markdown_content: str,
    sources: List[Dict[str, Any]],
) -> GuardrailResult:
    """
    Output Guardrail for generated reports:
    - Redacts any accidental credential/secret leakage.
    - Verifies citations against actual retrieved source records.
    """
    if not settings.GUARDRAILS_ENABLED:
        return GuardrailResult(passed=True, sanitized_text=markdown_content)

    warnings: List[str] = []
    sanitized, secret_count = redact_secrets(markdown_content)
    if secret_count > 0:
        warnings.append(f"Redacted {secret_count} secret-like token(s) from generated report.")

    citation_check = validate_report_citations(sanitized, sources)
    if not citation_check.is_valid:
        warnings.append(
            f"Detected {len(citation_check.unresolved_citations)} unresolved citation link(s) not in retrieved sources."
        )
        logger.warning(f"Output guardrail citation warning: {citation_check.unresolved_citations}")

    return GuardrailResult(
        passed=True,
        sanitized_text=sanitized,
        warnings=warnings,
    )
