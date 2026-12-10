# src/oci_logan_mcp/confirmation.py
"""Two-factor confirmation for destructive MCP tool operations.

Prevents accidental or automated delete/update of OCI resources by requiring
a server-generated request-bound token AND a per-user hashed secret.

Fail-closed: if no secret is configured, guarded tools refuse to execute.
"""

import hashlib
import json
import logging
import secrets
import time
from typing import Any, Dict

from .secret_store import SecretStore

logger = logging.getLogger(__name__)

GUARDED_TOOLS = frozenset({
    "delete_alert",
    "delete_saved_search",
    "delete_dashboard",
    "delete_playbook",
    "update_alert",
    "update_saved_search",
    "add_dashboard_tile",
    # Creates also require server-side confirmation: descriptions previously
    # said "APPROVAL REQUIRED" but the server did not enforce it, so a
    # misaligned client could create OCI resources without the user's
    # explicit secret.
    "create_alert",
    "create_saved_search",
    "create_dashboard",
    "create_log_source_from_sample",
})

NON_DESTRUCTIVE_MUTATION_EXEMPTIONS: dict[str, str] = {
    "save_learned_query": "Additive learned-query state; overwrite paths require explicit force/rename behavior.",
    "remember_preference": "Additive preference signal with no deletion of managed resources.",
    "record_investigation": "Creates a fresh pb_<uuid> playbook record through PlaybookRecorder.",
    "generate_incident_report": "Persists local report artifacts without deleting managed resources.",
    "prepare_report_delivery": "Persists local report delivery confirmation state without publishing externally.",
    "setup_confirmation_secret": "Bootstraps confirmation secret and refuses overwrite through the tool handler.",
    "set_compartment": "Updates current session context only.",
    "set_namespace": "Updates current session context only.",
    "update_tenancy_context": "Updates local tenancy metadata; no deletion of managed resources.",
    "deliver_report": "Outbound delivery is explicitly requested and does not mutate OCI/local persisted state destructively.",
    "send_to_slack": "Outbound notification only.",
    "send_to_telegram": "Outbound notification only.",
}

_SUMMARY_KEYS: Dict[str, list] = {
    "delete_alert": ["alert_id", "origin", "deletion"],
    "delete_saved_search": ["saved_search_id", "dependencies"],
    "delete_dashboard": ["dashboard_id"],
    "delete_playbook": ["playbook_id"],
    "update_alert": ["alert_id", "display_name", "severity", "query", "linked_alerts", "origin"],
    "update_saved_search": [
        "saved_search_id", "display_name", "query", "visualization_type", "region", "linked_alerts",
    ],
    "add_dashboard_tile": ["dashboard_id", "title", "query", "visualization_type"],
    "create_alert": [
        "display_name", "query", "destination_topic_id",
        "schedule", "threshold_value", "threshold_operator", "severity",
    ],
    "create_saved_search": [
        "display_name", "query", "description", "category",
    ],
    "create_dashboard": [
        "display_name", "tiles",
    ],
    "create_log_source_from_sample": [
        "source_name", "parser_name", "format", "log_group_id",
        "entity_type", "filename", "overwrite",
        "acknowledge_data_review", "verification_time_range", "poll_attempts",
        "sample_line_count", "data_warning",
    ],
    "run_query": [
        "query", "time_range", "time_start", "time_end",
        "estimated_bytes", "estimated_cost_usd", "estimate_confidence",
    ],
}

_COMMON_SCOPE_SUMMARY_KEYS = [
    "compartment_id",
    "namespace",
    "log_group_id",
    "target_ocid",
    "audit_ref",
    "argus_owned",
    "argus_audit_ref",
]


class ConfirmationManager:
    """Manages two-factor confirmation tokens for destructive operations.

    Factor 1: Server-generated single-use token bound to exact tool+args.
    Factor 2: Per-user secret verified via SecretStore.

    Tokens are consumed on any validation attempt (success or failure).
    """

    def __init__(self, secret_store: SecretStore, token_expiry_seconds: int = 300):
        self._secret_store = secret_store
        self._token_expiry_seconds = token_expiry_seconds
        self._pending: Dict[str, Dict[str, Any]] = {}

    def is_guarded(self, tool_name: str) -> bool:
        """Return True if the tool requires confirmation."""
        return tool_name in GUARDED_TOOLS

    def is_guarded_call(self, tool_name: str, arguments: dict) -> bool:
        """Context-aware guard check. For run_query, checks budget_override flag."""
        if tool_name == "run_query":
            return bool(arguments.get("budget_override"))
        return tool_name in GUARDED_TOOLS

    def availability_status(self) -> str:
        """Return confirmation secret state: available, missing, or invalid."""
        if not self._secret_store.has_secret():
            return "missing"
        if not self._secret_store.is_valid():
            return "invalid"
        return "available"

    def is_available(self) -> bool:
        """Return True if the confirmation secret is configured."""
        return self.availability_status() == "available"

    def request_confirmation(
        self,
        tool_name: str,
        arguments: Dict[str, Any],
        summary_extras: Dict[str, Any] = None,
        *, scope: dict | None = None,
    ) -> Dict[str, Any]:
        """Generate a confirmation token bound to this exact request.

        Returns a human-readable summary, the token, and instructions.

        ``summary_extras`` are displayed in the human-readable summary but
        excluded from the fingerprint, so the second call doesn't need to
        repeat them to validate.
        """
        self._cleanup_expired()

        token = secrets.token_hex(24)
        self._pending[token] = {
            "fingerprint": self._fingerprint(tool_name, arguments, scope),
            "created_at": time.time(),
        }

        summary_args = {**arguments, **(summary_extras or {})}
        summary = self._build_summary(tool_name, summary_args, scope)

        logger.info(
            "Confirmation requested for %s (token=%s...)", tool_name, token[:8]
        )

        return {
            "status": "confirmation_required",
            "confirmation_token": token,
            "summary": summary,
            "expires_in_seconds": self._token_expiry_seconds,
            "instructions": (
                "IMPORTANT: You MUST show this confirmation summary to the user "
                "and ASK them to provide their confirmation secret. "
                "NEVER reuse a secret from a previous operation. "
                "Wait for the user's explicit response before proceeding.\n\n"
                "To proceed, re-invoke this tool with the same arguments plus:\n"
                "  - confirmation_token: the token above\n"
                "  - confirmation_secret: the secret the user provides NOW"
            ),
        }

    def validate_confirmation(
        self,
        token: str,
        secret: str,
        tool_name: str,
        arguments: Dict[str, Any],
        *, scope: dict | None = None,
    ) -> bool:
        """Validate a confirmation token+secret+tool+args. Consumes the token."""
        self._cleanup_expired()

        # Always consume — even failed attempts burn the token
        pending = self._pending.pop(token, None)
        if pending is None:
            logger.warning("Confirmation rejected: invalid or expired token")
            return False

        if time.time() - pending["created_at"] > self._token_expiry_seconds:
            logger.warning("Confirmation rejected: token expired")
            return False

        if not self._secret_store.verify_secret(secret):
            logger.warning("Confirmation rejected: wrong secret")
            return False

        expected_fp = pending["fingerprint"]
        actual_fp = self._fingerprint(tool_name, arguments, scope)
        if actual_fp != expected_fp:
            logger.warning(
                "Confirmation rejected: tool/args mismatch (expected=%s, got=%s)",
                expected_fp[:12],
                actual_fp[:12],
            )
            return False

        logger.info(
            "Confirmation approved for %s (token=%s...)", tool_name, token[:8]
        )
        return True

    def _fingerprint(self, tool_name: str, arguments: Dict[str, Any], scope: dict | None = None) -> str:
        """SHA-256 fingerprint of canonicalized (tool_name, arguments)."""
        clean = {
            k: v
            for k, v in sorted(arguments.items())
            if k not in ("confirmation_token", "confirmation_secret", "confirmation_secret_confirm")
        }
        canonical = json.dumps({"tool": tool_name, "args": clean, "scope": scope or {}}, sort_keys=True)
        return hashlib.sha256(canonical.encode()).hexdigest()

    def _build_summary(self, tool_name: str, arguments: Dict[str, Any], scope: dict | None = None) -> str:
        """Build a human-readable summary of the pending operation."""
        action = tool_name.replace("_", " ").upper()
        parts = [f"Action: {action}"]
        if scope is not None:
            parts.append(f"Scope: compartment={scope.get('compartment_id')}, namespace={scope.get('namespace')}")
        summary_keys = dict.fromkeys([
            *_SUMMARY_KEYS.get(tool_name, []),
            *_COMMON_SCOPE_SUMMARY_KEYS,
        ])
        for key in summary_keys:
            if key in arguments:
                val = str(arguments[key])
                if key not in ("data_warning", "linked_alerts", "origin", "deletion") and len(val) > 120:
                    val = val[:120] + "..."
                parts.append(f"  {key}: {val}")
        return "\n".join(parts)

    def _cleanup_expired(self) -> None:
        """Remove expired tokens to prevent memory leaks."""
        now = time.time()
        expired = [
            t
            for t, p in self._pending.items()
            if now - p["created_at"] > self._token_expiry_seconds
        ]
        for t in expired:
            del self._pending[t]
