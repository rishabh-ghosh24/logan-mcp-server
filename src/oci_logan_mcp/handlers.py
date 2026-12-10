"""MCP request handlers for tool and resource operations."""

import hashlib
import asyncio
from contextlib import asynccontextmanager
from functools import partial
import json
import logging
import secrets
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from .query_engine import QueryEngine
from .schema_manager import SchemaManager
from .visualization import VisualizationEngine, ChartType
from .validator import QueryValidator
from .saved_search import SavedSearchService
from .saved_search_dependencies import DependencyInspectionError, SavedSearchInUse, require_unused
from .discovery import DEFAULT_LIMIT, compact_row, envelope, filter_rows, rank_sources
from .export import ExportService
from .client import OCILogAnalyticsClient
from .cache import CacheManager
from .query_logger import QueryLogger
from .context_manager import ContextManager
from .user_store import UserStore
from .preferences import PreferenceStore
from .query_auto_saver import QueryAutoSaver
from .config import Settings
from .resources import get_syntax_guide, get_reference_docs
from .alarm_service import AlarmService, DEFAULT_ALERT_SCHEDULE
from .alert_links import (DELETION_SCOPE, describe_linked_alerts, describe_origin,
                          find_alerts_for_saved_search, linked_alert_from_alarm)
from .dashboard_service import DashboardService
from .notification_service import NotificationService
from .confirmation import ConfirmationManager
from .secret_store import SecretStore
from .audit import AuditLogger, audit_client_context
from .read_only_guard import MUTATING_TOOLS, ReadOnlyError, raise_if_read_only
from .diff_tool import DiffTool
from .pivot_tool import PivotTool
from .ingestion_health import IngestionHealthTool
from .parser_triage import ParserTriageTool
from .investigate import InvestigateIncidentTool
from .alarm_postmortem import WhyDidThisFireTool
from .rare_events import RareEventsTool
from .trace_lookup import TraceRequestIdTool
from .related_resources import RelatedDashboardsAndSearchesTool
from .log_source_builder import (
    DATA_WARNING,
    LogSourceFromSampleTool,
    infer_csv_field_paths,
    normalize_sample_logs,
)
from .budget_tracker import BudgetExceededError
from .playbook_recorder import PlaybookRecorder
from .playbook_store import PlaybookNotFoundError, PlaybookStore
from .report_delivery import ReportDeliveryError, ReportDeliveryService
from .report_generator import ReportGenerationError, ReportGenerator
from .report_store import (
    InvalidReportIdError,
    ReportNotFoundError,
    ReportStore,
    ReportStoreCorruptError,
    ReportStoreError,
)
from .sanitize import sanitize_query_text
from .promote import SINGLE_USER_MIN_INTEREST
from .metrics.audit import METRIC_TOOLS, metric_audit_arguments, metric_audit_summary
from .metrics.runtime import MonitoringRuntime
from .metrics.serialization import metrics_content
from .metrics.service import MetricsService
from .metrics.resources import read_monitoring_resource

if TYPE_CHECKING:
    from .catalog import CatalogEntry

logger = logging.getLogger(__name__)


def _dumps(payload: Any, **kwargs: Any) -> str:
    """Serialise a tool result for the wire: compact separators, unicode kept, dates as text.
    Whitespace in JSON is pure token cost for the model, so no indentation is ever sent."""
    kwargs.pop("indent", None)
    kwargs.setdefault("default", str)
    kwargs.setdefault("ensure_ascii", False)
    return json.dumps(payload, separators=(",", ":"), **kwargs)

REPORT_EMAIL_TOPIC_PREFERENCE_KEY = "report.email_topic"
COMPARTMENT_PREFERENCE_KEY = "default_compartment_id"
REQUIRED_AUDIT_TOOLS = frozenset({
    *MUTATING_TOOLS,
    "export_results",
    "export_transcript",
    "investigate_and_generate_report",
})
SCOPE_SETTERS = frozenset({"set_namespace", "set_compartment", "update_tenancy_context"})


class ScopeGuard:
    """Keep scope stable during reads and give waiting scope changes priority."""

    def __init__(self):
        self._condition = asyncio.Condition()
        self._readers = 0
        self._writer = False
        self._waiting_writers = 0

    @asynccontextmanager
    async def shared(self):
        async with self._condition:
            await self._condition.wait_for(lambda: not self._writer and not self._waiting_writers)
            self._readers += 1
        try:
            yield
        finally:
            async with self._condition:
                self._readers -= 1
                self._condition.notify_all()

    @asynccontextmanager
    async def exclusive(self):
        async with self._condition:
            self._waiting_writers += 1
            try:
                await self._condition.wait_for(lambda: not self._writer and not self._readers)
                self._writer = True
            finally:
                self._waiting_writers -= 1
                self._condition.notify_all()
        try:
            yield
        finally:
            async with self._condition:
                self._writer = False
                self._condition.notify_all()


class MCPHandlers:
    """Handlers for MCP tool and resource requests."""

    def __init__(
        self,
        settings: Settings,
        oci_client: OCILogAnalyticsClient,
        cache: CacheManager,
        query_logger: QueryLogger,
        context_manager: ContextManager,
        user_store: UserStore,
        preference_store: Optional[PreferenceStore] = None,
        secret_store: Optional[SecretStore] = None,
        audit_logger: Optional[AuditLogger] = None,
        scope_guard: ScopeGuard | None = None,
        metrics_runtime: MonitoringRuntime | None = None,
    ):
        """Initialize MCP handlers."""
        self.settings = settings
        self.scope_guard = scope_guard if scope_guard is not None else ScopeGuard()
        self.oci_client = oci_client
        self.cache = cache
        self.query_logger = query_logger
        self.context_manager = context_manager
        self.user_store = user_store
        self.preference_store = preference_store
        self.audit_logger = audit_logger
        self._shared_compartment_id = None
        self._logs_last_tested = None
        if preference_store is not None:
            remembered = preference_store.get(COMPARTMENT_PREFERENCE_KEY)
            if isinstance(remembered, dict) and isinstance(remembered.get('resolved_value'), str):
                self._shared_compartment_id = remembered['resolved_value'] or None

        if secret_store is None:
            from pathlib import Path
            secret_store = SecretStore(Path("/dev/null/no_secret"))
        self.secret_store = secret_store

        # Initialize services
        self.schema_manager = SchemaManager(oci_client, cache)

        from .query_estimator import QueryEstimator
        from .budget_tracker import BudgetTracker, BudgetLimits
        import uuid

        self._query_estimator = QueryEstimator(oci_client, settings)
        # Share the AuditLogger's session_id with the BudgetTracker so a
        # debugger can correlate budget state with audit entries by a single id.
        session_id = (
            audit_logger.session_id if audit_logger is not None else uuid.uuid4().hex
        )
        self._budget_tracker = BudgetTracker(
            session_id=session_id,
            limits=BudgetLimits(
                enabled=settings.budget.enabled,
                max_queries_per_session=settings.budget.max_queries_per_session,
                max_bytes_per_session=settings.budget.max_bytes_per_session,
                max_cost_usd_per_session=settings.budget.max_cost_usd_per_session,
            ),
        )
        self.query_engine = QueryEngine(
            oci_client, cache, query_logger,
            estimator=self._query_estimator,
            budget_tracker=self._budget_tracker,
        )
        self.metrics_service = MetricsService(
            settings, oci_client, self._budget_tracker,
            metrics_runtime if metrics_runtime is not None else MonitoringRuntime(),
        )
        self.diff_tool = DiffTool(self.query_engine)
        self.pivot_tool = PivotTool(self.query_engine)
        self.ingestion_health_tool = IngestionHealthTool(
            self.query_engine, self.schema_manager, settings,
        )
        self.parser_triage_tool = ParserTriageTool(self.query_engine)
        self.investigate_tool = InvestigateIncidentTool(
            query_engine=self.query_engine,
            schema_manager=self.schema_manager,
            ingestion_health_tool=self.ingestion_health_tool,
            parser_triage_tool=self.parser_triage_tool,
            diff_tool=self.diff_tool,
            settings=settings,
            budget_tracker=self._budget_tracker,
        )
        self.why_did_this_fire_tool = WhyDidThisFireTool(
            oci_client=oci_client,
            query_engine=self.query_engine,
        )
        self.find_rare_events_tool = RareEventsTool(self.query_engine)
        self.report_generator = ReportGenerator()
        self.report_store = ReportStore(
            self.settings.report_delivery.artifact_dir,
            user_id=user_store.user_id,
        )
        self.trace_request_id_tool = TraceRequestIdTool(self.pivot_tool)
        self.log_source_builder_tool = LogSourceFromSampleTool(
            oci_client=oci_client,
            query_engine=self.query_engine,
        )
        self.validator = QueryValidator(self.schema_manager)
        self.visualization = VisualizationEngine()
        self.alarm_service = AlarmService(oci_client, cache)
        self.saved_search = SavedSearchService(oci_client, cache, alarm_service=self.alarm_service)
        self.export_service = ExportService()
        self.auto_saver = QueryAutoSaver(context_manager, user_store=user_store)
        self.dashboard_service = DashboardService(oci_client, cache)
        self.notification_service = NotificationService(settings, oci_client=oci_client)
        self.report_delivery_service = ReportDeliveryService(
            settings=settings,
            notification_service=self.notification_service,
            audit_logger=audit_logger,
            user_id=user_store.user_id,
        )
        # Wire unified query catalog
        from .catalog import UnifiedCatalog
        self.catalog = UnifiedCatalog(base_dir=user_store.base_dir)
        self.related_dashboards_and_searches_tool = RelatedDashboardsAndSearchesTool(
            dashboard_service=self.dashboard_service,
            saved_search_service=self.saved_search,
            catalog=self.catalog,
        )
        playbook_db_path = (
            user_store.base_dir / "users" / user_store.user_id / "playbooks.sqlite3"
        )
        self.playbook_store = PlaybookStore(playbook_db_path)
        if audit_logger is not None:
            self.playbook_recorder = PlaybookRecorder(
                audit_logger=audit_logger,
                store=self.playbook_store,
                owner=user_store.user_id,
            )
        else:
            self.playbook_recorder = None
        self.confirmation_manager = ConfirmationManager(
            secret_store=secret_store,
            token_expiry_seconds=settings.guardrails.token_expiry_seconds,
        )

    async def handle_tool_call(
        self, name: str, arguments: Dict[str, Any], *, client_metadata: dict | None = None
    ) -> List[Dict[str, Any]]:
        """Choose one scope-lock mode for the complete tool operation."""
        lock = self.scope_guard.exclusive if name in SCOPE_SETTERS else self.scope_guard.shared
        async with lock():
            handlers = {
                # Schema exploration
                "list_log_sources": self._list_log_sources,
                "list_fields": self._list_fields,
                "list_entities": self._list_entities,
                "list_parsers": self._list_parsers,
                "list_labels": self._list_labels,
                "list_saved_searches": self._list_saved_searches,
                "list_log_groups": self._list_log_groups,
                # Query execution
                "validate_query": self._validate_query,
                "run_query": self._run_query,
                "run_saved_search": self._run_saved_search,
                "run_batch_queries": self._run_batch_queries,
                "diff_time_windows": self._diff_time_windows,
                "pivot_on_entity": self._pivot_on_entity,
                "ingestion_health": self._ingestion_health,
                "parser_failure_triage": self._parser_failure_triage,
                "investigate_incident": self._investigate_incident,
                "investigate_and_generate_report": self._investigate_and_generate_report,
                "generate_incident_report": self._generate_incident_report,
                "get_report_delivery_options": self._get_report_delivery_options,
                "prepare_report_delivery": self._prepare_report_delivery,
                "list_notification_topics": self._list_notification_topics,
                "get_incident_report": self._get_incident_report,
                "list_incident_reports": self._list_incident_reports,
                "deliver_report": self._deliver_report,
                "why_did_this_fire": self._why_did_this_fire,
                "find_rare_events": self._find_rare_events,
                "create_log_source_from_sample": self._create_log_source_from_sample,
                "trace_request_id": self._trace_request_id,
                "related_dashboards_and_searches": self._related_dashboards_and_searches,
                # Visualization
                "visualize": self._visualize,
                # Export
                "export_results": self._export_results,
                # Configuration
                "set_compartment": self._set_compartment,
                "set_namespace": self._set_namespace,
                "get_current_context": self._get_current_context,
                "list_compartments": self._list_compartments,
                # Helper tools
                "test_connection": self._test_connection,
                "find_compartment": self._find_compartment,
                "get_query_examples": self._get_query_examples,
                "get_log_summary": self._get_log_summary,
                "setup_confirmation_secret": self._setup_confirmation_secret,
                # Memory & context
                "save_learned_query": self._save_learned_query,
                "update_tenancy_context": self._update_tenancy_context,
                # Preferences
                "get_preferences": self._get_preferences,
                "remember_preference": self._remember_preference,
                # Alerts
                "create_alert": self._create_alert,
                "list_alerts": self._list_alerts,
                "update_alert": self._update_alert,
                "delete_alert": self._delete_alert,
                # Saved search CRUD
                "create_saved_search": self._create_saved_search,
                "update_saved_search": self._update_saved_search,
                "delete_saved_search": self._delete_saved_search,
                # Dashboards
                "create_dashboard": self._create_dashboard,
                "list_dashboards": self._list_dashboards,
                "add_dashboard_tile": self._add_dashboard_tile,
                "delete_dashboard": self._delete_dashboard,
                # Notifications
                "send_to_slack": self._send_to_slack,
                "send_to_telegram": self._send_to_telegram,
                # Estimation + Budget
                "explain_query": self._explain_query,
                "get_session_budget": self._get_session_budget,
                # Transcript export
                "export_transcript": self._export_transcript,
                # Investigation playbooks
                "record_investigation": self._record_investigation,
                "list_playbooks": self._list_playbooks,
                "get_playbook": self._get_playbook,
                "delete_playbook": self._delete_playbook,
            }
            handlers.update({tool: partial(self._metric_tool, tool) for tool in METRIC_TOOLS})
            with audit_client_context(client_metadata):
                return await self._handle_tool_call_locked(name, arguments, handlers, client_metadata=client_metadata)

    async def _handle_tool_call_locked(
        self, name: str, arguments: Dict[str, Any], handlers: Dict, *, client_metadata: dict | None = None
    ) -> List[Dict[str, Any]]:
        """Route a tool call while its effective scope is stable."""
        safe_diagnostics = (name in METRIC_TOOLS or name == 'get_current_context'
            or (name == 'test_connection' and arguments.get('service', 'logs') != 'logs'))
        effective_scope = {} if safe_diagnostics else self._effective_scope(arguments)

        user_id = self.user_store.user_id
        trace_id = f"trace_{secrets.token_hex(16)}"
        audit_ref = self._extract_audit_ref(arguments)
        audit_strictness = self._audit_strictness(name, arguments)

        # --- Invoked event (fires before every gate) ---
        if not self._write_audit_event(
            user=user_id,
            tool=name,
            args=arguments,
            outcome="invoked",
            trace_id=trace_id,
            audit_ref=audit_ref,
            audit_strictness=audit_strictness,
            client_metadata=client_metadata,
        ) and audit_strictness == "required":
            return self._audit_blocked_response(name, audit_strictness)

        handler = handlers.get(name)
        if not handler:
            self._write_audit_event(
                user=user_id,
                tool=name,
                args=arguments,
                outcome="unknown_tool",
                trace_id=trace_id,
                audit_ref=audit_ref,
                audit_strictness=audit_strictness,
                client_metadata=client_metadata,
                result_summary={"success": False, "error": "Unknown tool"},
                blocked=True,
                block_reason="unknown_tool",
            )
            return [{"type": "text", "text": f"Unknown tool: {name}", "is_error": True}]

        # --- Read-only guard (runs BEFORE confirmation gate) ---
        try:
            raise_if_read_only(name, read_only=self.settings.read_only)
        except ReadOnlyError as e:
            self._write_audit_event(
                user=user_id,
                tool=name,
                args=arguments,
                outcome="read_only_blocked",
                trace_id=trace_id,
                audit_ref=audit_ref,
                audit_strictness=audit_strictness,
                client_metadata=client_metadata,
                result_summary={"success": False, "error": str(e)},
                blocked=True,
                block_reason="read_only",
            )
            return [{"type": "text", "is_error": True, "text": _dumps({
                "status": "read_only_blocked",
                "tool": name,
                "error": str(e),
            }, indent=2)}]

        dependency_extras = None
        if (name == "delete_saved_search" and arguments.get("saved_search_id")
                and not arguments.get("confirmation_token")):
            try:
                report = await self.saved_search.deletion_dependencies(
                    arguments["saved_search_id"], effective_scope["compartment_id"],
                )
                require_unused(report)
            except (DependencyInspectionError, SavedSearchInUse) as error:
                self._write_audit_event(
                    user=user_id, tool=name, args=self._clean_args_for_audit(name, arguments),
                    outcome="dependency_blocked", trace_id=trace_id, audit_ref=audit_ref,
                    audit_strictness=audit_strictness, client_metadata=client_metadata,
                    result_summary={"success": False, "error_type": type(error).__name__},
                    blocked=True, block_reason="saved_search_dependencies",
                )
                return self._saved_search_dependency_error(error)
            dependency_extras = {"dependencies": (
                "No detection rules found in the selected compartment. "
                "Dependencies will be checked again before deletion; other compartments are not inspected."
            )}

        # --- Confirmation gate for guarded operations ---
        guarded_call = self.confirmation_manager.is_guarded_call(name, arguments)
        if guarded_call:
            clean_args = self._clean_args_for_audit(name, arguments)

            if not self.confirmation_manager.is_available():
                status = self.confirmation_manager.availability_status()
                if self.audit_logger:
                    self._write_audit_event(
                        user=user_id,
                        tool=name,
                        args=clean_args,
                        outcome="confirmation_unavailable",
                        trace_id=trace_id,
                        audit_ref=audit_ref,
                        audit_strictness=audit_strictness,
                        client_metadata=client_metadata,
                        result_summary={"success": False, "status": status},
                        blocked=True,
                        block_reason="confirmation_unavailable",
                    )
                return [{"type": "text", "is_error": True, "text": _dumps(
                    self._build_confirmation_unavailable_response(status),
                    indent=2,
                )}]

            token = arguments.get("confirmation_token")
            secret = arguments.get("confirmation_secret", "")

            if not token:
                summary_extras = dependency_extras
                if name == "run_query" and self._query_estimator is not None:
                    try:
                        est = await self._query_estimator.estimate(
                            query=arguments.get("query", ""),
                            time_range=arguments.get("time_range"),
                            time_start=arguments.get("time_start"),
                            time_end=arguments.get("time_end"),
                            compartment_id=effective_scope["compartment_id"],
                            include_subcompartments=effective_scope["include_subcompartments"],
                        )
                        summary_extras = {
                            "estimated_bytes": est.estimated_bytes,
                            "estimated_cost_usd": est.estimated_cost_usd,
                            "estimate_confidence": est.confidence,
                        }
                    except Exception:
                        summary_extras = None
                elif name == "create_log_source_from_sample":
                    try:
                        sample_line_count, _ = self._sample_audit_payload(arguments)
                    except Exception:
                        sample_line_count = "unknown"
                    summary_extras = {
                        "data_warning": DATA_WARNING,
                        "sample_line_count": sample_line_count,
                    }
                elif name in ("update_saved_search", "update_alert", "delete_alert"):
                    try:
                        summary_extras = await self._alert_summary_extras(name, arguments) or None
                    except Exception:
                        logger.warning("Alert lookup failed for %s; confirming without the extra lines", name)
                        summary_extras = None
                if not self._write_audit_event(
                    user=user_id,
                    tool=name,
                    args=clean_args,
                    outcome="confirmation_requested",
                    trace_id=trace_id,
                    audit_ref=audit_ref,
                    audit_strictness=audit_strictness,
                    client_metadata=client_metadata,
                    result_summary={"success": True, "status": "confirmation_required"},
                ) and audit_strictness == "required":
                    return self._audit_blocked_response(name, audit_strictness)
                confirmation = self.confirmation_manager.request_confirmation(
                    name, arguments, summary_extras=summary_extras, scope=effective_scope,
                )
                return [{"type": "text", "text": _dumps(confirmation, indent=2)}]

            if not self.confirmation_manager.validate_confirmation(
                token, secret, name, arguments, scope=effective_scope,
            ):
                self._write_audit_event(
                    user=user_id,
                    tool=name,
                    args=clean_args,
                    outcome="confirmation_failed",
                    trace_id=trace_id,
                    audit_ref=audit_ref,
                    audit_strictness=audit_strictness,
                    client_metadata=client_metadata,
                    result_summary={"success": False, "status": "confirmation_failed"},
                    blocked=True,
                    block_reason="confirmation_failed",
                )
                return [{"type": "text", "is_error": True, "text": _dumps({
                    "status": "confirmation_failed",
                    "error": "Invalid/expired token, wrong secret, or arguments changed. "
                             "Request a new confirmation token.",
                }, indent=2)}]

            if not self._write_audit_event(
                user=user_id,
                tool=name,
                args=clean_args,
                outcome="confirmed",
                trace_id=trace_id,
                audit_ref=audit_ref,
                audit_strictness=audit_strictness,
                client_metadata=client_metadata,
                result_summary={"success": True, "status": "confirmed"},
            ) and audit_strictness == "required":
                return self._audit_blocked_response(name, audit_strictness)

            # Strip confirmation params before passing to handler while preserving
            # non-secret payloads that may be redacted in audit entries.
            arguments = self._strip_confirmation_args(arguments)
            arguments = {
                **arguments,
                "compartment_id": effective_scope["compartment_id"],
                "include_subcompartments": effective_scope["include_subcompartments"],
            }

        start = time.perf_counter()
        try:
            result = await handler(arguments)
            elapsed_ms = int((time.perf_counter() - start) * 1000)
            self._write_audit_event(
                user=user_id,
                tool=name,
                args=arguments,
                outcome="executed",
                trace_id=trace_id,
                audit_ref=audit_ref,
                audit_strictness=audit_strictness,
                client_metadata=client_metadata,
                result_summary=(metric_audit_summary(json.loads(result[0]['text']), execution_ms=elapsed_ms)
                    if safe_diagnostics else self._summarize_tool_result(result, elapsed_ms)),
            )
            return result
        except (DependencyInspectionError, SavedSearchInUse) as error:
            self._write_audit_event(
                user=user_id, tool=name, args=self._clean_args_for_audit(name, arguments),
                outcome="dependency_blocked", trace_id=trace_id, audit_ref=audit_ref,
                audit_strictness=audit_strictness, client_metadata=client_metadata,
                result_summary={"success": False, "error_type": type(error).__name__},
                blocked=True, block_reason="saved_search_dependencies",
            )
            return self._saved_search_dependency_error(error)
        except asyncio.CancelledError:
            if safe_diagnostics:
                self._write_audit_event(
                    user=user_id, tool=name, args=arguments, outcome='cancelled',
                    trace_id=trace_id, audit_ref=audit_ref, audit_strictness=audit_strictness,
                    client_metadata=client_metadata,
                    result_summary={'success': False, 'execution_ms': int((time.perf_counter()-start)*1000)},
                )
            raise
        except Exception as e:
            if safe_diagnostics:
                logger.error('Monitoring or service diagnostics failed for %s', name)
            else:
                logger.exception(f"Error in tool {name}")
            elapsed_ms = int((time.perf_counter() - start) * 1000)
            self._write_audit_event(
                user=user_id,
                tool=name,
                args=arguments,
                outcome="execution_failed",
                trace_id=trace_id,
                audit_ref=audit_ref,
                audit_strictness=audit_strictness,
                client_metadata=client_metadata,
                result_summary={
                    "success": False,
                    "execution_ms": elapsed_ms,
                    "error_type": type(e).__name__,
                },
                error='Service operation failed.' if safe_diagnostics else str(e),
                error_type=type(e).__name__,
            )
            if safe_diagnostics:
                return self._error_response('service_unavailable', 'The service operation could not complete. Check configuration and retry explicitly.')
            return [{"type": "text", "text": f"Error executing {name}: {str(e)}", "is_error": True}]

    async def _alert_summary_extras(self, name: str, arguments: Dict) -> Dict[str, str]:
        """Lines for a confirmation summary, computed before the write: which alerts a query
        change affects, who made an alert that is not ours, and what a deletion leaves behind."""
        extras: Dict[str, str] = {}
        if name == "update_saved_search":
            if arguments.get("query"):
                alerts = await find_alerts_for_saved_search(self.oci_client, arguments["saved_search_id"])
                line = describe_linked_alerts(alerts, via="saved_search")
                if line:
                    extras["linked_alerts"] = line
            return extras
        alarm = await self.oci_client.get_alarm(arguments["alert_id"])
        if name == "update_alert" and arguments.get("query"):
            extras["linked_alerts"] = describe_linked_alerts([linked_alert_from_alarm(alarm)], via="alert")
        origin = describe_origin(alarm)
        if origin:
            extras["origin"] = origin
        if name == "delete_alert":
            extras["deletion"] = DELETION_SCOPE
        return extras

    async def _metric_tool(self, name: str, arguments: Dict) -> List[Dict]:
        result = await self.metrics_service.call(name, arguments, shared_compartment_id=self._shared_compartment_id)
        return metrics_content(result.payload, is_error=result.is_error)

    def _json_response(self, payload: Any) -> List[Dict]:
        return [{"type": "text", "text": _dumps(payload, indent=2, default=str)}]

    def _operation_response(self, payload: Dict) -> List[Dict]:
        """Keep completed work visible while classifying an operation's failure."""
        result = self._json_response(payload)
        if payload.get("partial_failure") or payload.get("status") in {
            "error", "failed", "partial", "partial_failure",
        }:
            result[0]["is_error"] = True
        return result

    def _error_response(self, error_code: str, message: str, **extra: Any) -> List[Dict]:
        payload = {"status": "error", "error_code": error_code, "error": message}
        payload.update(extra)
        return [{**item, "is_error": True} for item in self._json_response(payload)]

    def _saved_search_dependency_error(self, error: RuntimeError) -> List[Dict]:
        if isinstance(error, SavedSearchInUse):
            return self._error_response('saved_search_in_use', str(error), dependencies=error.report)
        return self._error_response('dependency_inspection_failed', str(error))

    def _audit_strictness(self, tool_name: str, arguments: Dict[str, Any]) -> str:
        if self.confirmation_manager.is_guarded_call(tool_name, arguments):
            return "required"
        if tool_name in REQUIRED_AUDIT_TOOLS:
            return "required"
        return "best_effort"

    def _write_audit_event(
        self,
        *,
        user: str,
        tool: str,
        args: Dict[str, Any],
        outcome: str,
        trace_id: str,
        audit_ref: Optional[str],
        audit_strictness: str,
        result_summary: Any = "",
        error: str = "",
        error_type: Optional[str] = None,
        blocked: Optional[bool] = None,
        block_reason: Optional[str] = None,
        client_metadata: dict | None = None,
    ) -> bool:
        if self.audit_logger is None:
            if audit_strictness == "required":
                logger.error(
                    "Required audit logger unavailable for %s outcome=%s",
                    tool,
                    outcome,
                )
                return False
            return True
        try:
            self.audit_logger.log(
                user=user,
                tool=tool,
                args=self._clean_args_for_audit(tool, args),
                outcome=outcome,
                result_summary=result_summary,
                error=error,
                error_type=error_type,
                trace_id=trace_id,
                audit_ref=audit_ref,
                audit_strictness=audit_strictness,
                blocked=blocked,
                block_reason=block_reason,
                client_metadata=client_metadata,
            )
            return True
        except Exception as e:
            logger.warning("%s audit entry failed for %s: %s", outcome, tool, e)
            return False

    def _audit_blocked_response(
        self, tool_name: str, audit_strictness: str
    ) -> List[Dict[str, str]]:
        return [{**item, "is_error": True} for item in self._json_response({
            "status": "audit_blocked",
            "tool": tool_name,
            "audit_strictness": audit_strictness,
            "error": (
                "Audit logging failed. This operation was not executed because "
                "it requires a durable audit entry before side effects are allowed."
            ),
        })]

    @staticmethod
    def _extract_audit_ref(arguments: Dict[str, Any]) -> Optional[str]:
        value = arguments.get("audit_ref")
        return value if isinstance(value, str) and value else None

    @staticmethod
    def _summarize_tool_result(
        result: List[Dict[str, Any]], execution_ms: int
    ) -> Dict[str, Any]:
        summary: Dict[str, Any] = {
            "success": not any(item.get("is_error") for item in (result or [])),
            "execution_ms": execution_ms,
            "item_count": len(result or []),
        }
        if not result:
            return summary

        first = result[0]
        result_type = first.get("type")
        summary["first_result_type"] = result_type
        if result_type == "image":
            data = first.get("data", "")
            summary["mime_type"] = first.get("mimeType", "image/png")
            summary["byte_length"] = len(data) if isinstance(data, str) else 0
            return summary

        text = first.get("text", "")
        if not isinstance(text, str):
            text = str(text)
        summary["text_length"] = len(text)
        if text:
            sanitized_preview = sanitize_query_text(text[:200])
            summary["preview"] = (
                sanitized_preview if sanitized_preview is not None else "<redacted>"
            )
        try:
            payload = json.loads(text)
        except Exception:
            return summary

        if isinstance(payload, list):
            summary["row_count"] = len(payload)
            if payload and isinstance(payload[0], dict):
                summary["first_keys"] = sorted(payload[0].keys())[:10]
            if payload and all(isinstance(row, dict) and type(row.get("success")) is bool for row in payload):
                succeeded = sum(row["success"] for row in payload)
                failed = len(payload) - succeeded
                summary.update(
                    succeeded_count=succeeded, failed_count=failed,
                    partial_failure=bool(succeeded and failed),
                    status="partial" if succeeded and failed else "failed" if failed else "success",
                )
        elif isinstance(payload, dict):
            data = payload.get("data")
            if isinstance(data, dict):
                if isinstance(data.get("rows"), list):
                    summary["row_count"] = len(data["rows"])
                if isinstance(data.get("columns"), list):
                    summary["column_count"] = len(data["columns"])
            summary["top_level_keys"] = sorted(payload.keys())[:20]
            for key in (
                "status",
                "count",
                "total_count",
                "event_count",
                "row_count",
                "finding_count",
            ):
                if key in payload and isinstance(payload[key], (str, int, float, bool)):
                    summary[key] = payload[key]
        return summary

    def _clean_args_for_audit(self, tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        if (tool_name in METRIC_TOOLS
                or (tool_name == 'test_connection' and arguments.get('service', 'logs') != 'logs')):
            return metric_audit_arguments(tool_name, arguments)
        clean_args = self._strip_confirmation_args(arguments)
        if tool_name == "deliver_report":
            clean_args = dict(clean_args)
            if "recipients" in clean_args:
                clean_args["recipients"] = "<redacted>"
            report = clean_args.get("report")
            if isinstance(report, dict) and "markdown" in report:
                clean_args["report"] = dict(report)
                clean_args["report"]["markdown"] = "<redacted>"
        elif tool_name == "create_log_source_from_sample":
            clean_args = dict(clean_args)
            if "sample_logs" in clean_args:
                try:
                    sample_log_count, digest_payload = self._sample_audit_payload(clean_args)
                    clean_args["sample_logs"] = "<redacted>"
                    clean_args["sample_log_count"] = sample_log_count
                except Exception:
                    clean_args["sample_log_count"] = "unknown"
                    sample_logs = clean_args["sample_logs"]
                    clean_args["sample_logs"] = "<redacted>"
                    digest_payload = json.dumps(
                        sample_logs,
                        sort_keys=True,
                        default=str,
                    ).encode("utf-8")
                clean_args["sample_sha256"] = hashlib.sha256(digest_payload).hexdigest()
        return clean_args

    @staticmethod
    def _sample_audit_payload(arguments: Dict[str, Any]) -> tuple[int, bytes]:
        sample_logs = arguments.get("sample_logs", [])
        if arguments.get("format") == "csv":
            _, row_count, sample_content, header_content, _ = infer_csv_field_paths(sample_logs)
            return row_count, f"{header_content}\n{sample_content}".encode("utf-8")

        lines = normalize_sample_logs(sample_logs)
        return len(lines), ("\n".join(lines) + "\n").encode("utf-8")

    @staticmethod
    def _strip_confirmation_args(arguments: Dict[str, Any]) -> Dict[str, Any]:
        return {
            k: v for k, v in arguments.items()
            if k not in (
                "confirmation_token",
                "confirmation_secret",
                "confirmation_secret_confirm",
            )
        }

    def _build_confirmation_unavailable_response(self, status: str) -> Dict[str, str]:
        """Return user-facing guidance when confirmation is unavailable."""
        base = {
            "status": "confirmation_unavailable",
            "next_step": (
                "Call setup_confirmation_secret with confirmation_secret and "
                "confirmation_secret_confirm to create your safety password."
            ),
        }
        if status == "invalid":
            return {
                **base,
                "error": (
                    "Your confirmation secret file is invalid, so destructive "
                    "operations are blocked for safety."
                ),
                "message": (
                    "Recreate it with setup_confirmation_secret, or use "
                    "--reset-secret if you are recovering from the CLI."
                ),
            }
        return {
            **base,
            "error": (
                "A confirmation secret is required before destructive operations "
                "like update or delete."
            ),
            "message": (
                "Think of it like a sudo password for safety-sensitive changes. "
                "Read-only and additive tools will keep working normally."
            ),
        }

    async def handle_resource_read(self, uri: str) -> Any:
        """Handle resource read requests."""
        async with self.scope_guard.shared():
            return await self._handle_resource_read_locked(uri)

    async def _handle_resource_read_locked(self, uri: str) -> Any:
        """Read a resource while its namespace and compartment remain stable."""
        uri = str(uri)
        if uri in ('monitoring://syntax-guide', 'monitoring://query-templates'):
            return read_monitoring_resource(uri)
        if uri == "loganalytics://schema":
            return await self._read_schema_digest(uri)
        elif uri == "loganalytics://query-templates":
            entries = self.catalog.for_templates_resource()
            return {"templates": [self._catalog_entry_to_dict(e) for e in entries]}
        elif uri == "loganalytics://syntax-guide":
            return get_syntax_guide()
        elif uri == "loganalytics://recent-queries":
            return self.query_logger.get_recent_queries(limit=10)
        elif uri == "loganalytics://tenancy-context":
            return self.context_manager.get_tenancy_context()
        elif uri == "loganalytics://reference-docs":
            return get_reference_docs()
        else:
            raise ValueError(f"Unknown resource: {uri}")

    async def _read_schema_digest(self, uri: str) -> Dict[str, Any]:
        """The schema digest runs a budgeted query, so its read is audited like a tool call."""
        scope = self._effective_scope({})
        audit = {"user": self.user_store.user_id, "tool": f"resource:{uri}", "args": scope,
                 "trace_id": f"trace_{secrets.token_hex(16)}", "audit_ref": None, "audit_strictness": "best_effort"}
        self._write_audit_event(outcome="invoked", **audit)
        start = time.perf_counter()
        try:
            digest = await self.schema_manager.get_schema_digest(query_engine=self.query_engine, scope=scope)
        except Exception as e:
            self._write_audit_event(outcome="execution_failed", error=str(e), error_type=type(e).__name__,
                                    result_summary={"success": False, "error_type": type(e).__name__,
                                                    "execution_ms": int((time.perf_counter() - start) * 1000)},
                                    **audit)
            raise
        self._write_audit_event(outcome="executed", **audit, result_summary={
            "success": True, "execution_ms": int((time.perf_counter() - start) * 1000),
            "errors": sorted(digest.get("errors", {}))})
        return digest

    def _catalog_entry_to_dict(self, entry: "CatalogEntry") -> Dict[str, Any]:
        """Serialize a CatalogEntry to the query-templates resource wire format.
        Keep keys minimal and stable — MCP clients depend on this shape."""
        return {
            "name": entry.name,
            "description": entry.description,
            "query": entry.query,
        }

    # Tool implementations

    async def _list_log_sources(self, args: Dict) -> List[Dict]:
        """List log sources: keyword-ranked, sources with recent data first, bounded."""
        compartment_id, include_subs = self._resolve_scope(args)
        sources = await self.schema_manager.get_log_sources(compartment_id=compartment_id)
        # Auto-capture the whole catalog to tenancy context (suppressed in read-only mode)
        if not self.settings.read_only:
            self.context_manager.update_log_sources(sources)
        try:
            volume = await self.schema_manager.get_volume_by_source(self.query_engine, compartment_id, include_subs)
        except Exception as error:  # ranking by name alone is still a useful answer
            logger.warning("Volume by source unavailable for ranking: %s", error)
            volume = {}
        keyword = args.get("keyword")
        ranked = rank_sources(sources, keyword, volume)
        rows = [compact_row({**row, "records_in_window": volume.get(row.get("display_name") or "") or None})
                for row in ranked]
        return self._json_response(envelope("sources", rows, keyword=keyword, limit=args.get("limit", DEFAULT_LIMIT),
                                            names=[r.get("display_name") or r.get("name") for r in sources]))

    async def _resolve_source_name(self, source_name: Optional[str]) -> Optional[str]:
        """OCI's field filter wants the internal source name; accept the display name too."""
        if not source_name:
            return source_name
        try:
            sources = await self.schema_manager.get_log_sources()
        except Exception as error:  # the catalog is only a convenience here
            logger.warning("Could not resolve source name %r: %s", source_name, error)
            return source_name
        if any(row.get("name") == source_name for row in sources):
            return source_name
        wanted = source_name.strip().lower()
        for row in sources:
            if (row.get("display_name") or "").strip().lower() == wanted:
                return row.get("name") or source_name
        return source_name

    async def _list_fields(self, args: Dict) -> List[Dict]:
        """List fields: optional source filter (server side), keyword filter, bounded."""
        source_name = await self._resolve_source_name(args.get("source_name"))
        fields = await self.schema_manager.get_fields(source_name=source_name)
        field_dicts = [
            {
                "name": f.name,
                "display_name": getattr(f, "display_name", None),
                "data_type": f.data_type,
                "description": f.description,
                "possible_values": f.possible_values,
                "hint": f.hint,
            }
            for f in fields
        ]
        # Auto-capture to tenancy context (suppressed in read-only mode)
        if not self.settings.read_only:
            self.context_manager.update_confirmed_fields(field_dicts)
        keyword = args.get("keyword")
        # An uncurated hint is the full description again; send it only when it says something else
        curated = self.schema_manager.FIELD_HINTS
        rows = [compact_row({**row, "hint": None if row["name"] not in curated and row["hint"] == row["description"]
                             else row["hint"]})
                for row in filter_rows(field_dicts, keyword, ("name", "display_name", "description"))]
        out = envelope("fields", rows, keyword=keyword, limit=args.get("limit", DEFAULT_LIMIT),
                       names=[f["name"] for f in field_dicts])
        if source_name:
            out["source_name"] = source_name
        return self._json_response(out)

    async def _list_entities(self, args: Dict) -> List[Dict]:
        """List entities: optional type filter (server side), keyword filter, bounded."""
        entities = await self.schema_manager.get_entities(entity_type=args.get("entity_type"))
        keyword = args.get("keyword")
        rows = [compact_row(row) for row in filter_rows(entities, keyword, ("name", "entity_type", "hostname"))]
        return self._json_response(envelope("entities", rows, keyword=keyword, limit=args.get("limit", DEFAULT_LIMIT),
                                            names=[e.get("name", "") for e in entities]))

    async def _list_parsers(self, args: Dict) -> List[Dict]:
        """List parsers."""
        parsers = await self.schema_manager.get_parsers()
        return [{"type": "text", "text": _dumps(parsers, indent=2)}]

    async def _list_labels(self, args: Dict) -> List[Dict]:
        """List labels."""
        labels = await self.schema_manager.get_labels()
        return [{"type": "text", "text": _dumps(labels, indent=2)}]

    async def _list_saved_searches(self, args: Dict) -> List[Dict]:
        """List saved searches: keyword filter on name and description, bounded; rows unchanged."""
        searches = await self.saved_search.list_searches()
        keyword = args.get("keyword")
        rows = filter_rows(searches, keyword, ("display_name", "description"))
        return self._json_response(envelope("saved_searches", rows, keyword=keyword, limit=args.get("limit", DEFAULT_LIMIT),
                                            names=[r.get("display_name", "") for r in searches]))

    async def _list_log_groups(self, args: Dict) -> List[Dict]:
        """List log groups."""
        groups = await self.oci_client.list_log_groups()
        return [{"type": "text", "text": _dumps(groups, indent=2)}]

    async def _validate_query(self, args: Dict) -> List[Dict]:
        """Validate a query."""
        result = await self.validator.validate(
            query=args["query"],
            time_start=args.get("time_start"),
            time_end=args.get("time_end"),
        )
        result_dict = {
            "valid": result.valid,
            "errors": result.errors,
            "warnings": result.warnings,
            "suggestions": result.suggestions,
            "estimated_cost": result.estimated_cost,
            "suggested_fix": result.suggested_fix,
        }
        return [{"type": "text", "text": _dumps(result_dict, indent=2)}]

    def _effective_scope(self, arguments: Dict) -> Dict:
        compartment, include_subs = self._resolve_scope(arguments)
        return {
            "compartment_id": compartment or self.oci_client.compartment_id,
            "include_subcompartments": include_subs,
            "namespace": self.oci_client.namespace,
        }

    def _resolve_scope(self, args: Dict) -> tuple:
        """Resolve scope parameter to compartment_id and include_subcompartments."""
        scope = args.get("scope", "default")
        compartment_id = args.get("compartment_id")
        include_subs = args.get("include_subcompartments", True)

        if isinstance(include_subs, str):
            include_subs = include_subs.lower() in ("true", "yes", "1")

        if scope == "tenancy":
            tenancy_id = self.oci_client._config.get("tenancy")
            if tenancy_id:
                compartment_id = tenancy_id
                include_subs = True
                logger.info(f"Scope=tenancy: using tenancy OCID {tenancy_id[:50]}...")

        return compartment_id, include_subs

    async def _run_query(self, args: Dict) -> List[Dict]:
        """Execute a query."""
        compartment_id, include_subs = self._resolve_scope(args)
        budget_override = bool(args.get("budget_override", False))

        query_text = args["query"]
        query_hash = hashlib.sha256(query_text.encode("utf-8")).hexdigest()[:12]
        logger.info(
            "run_query: include_subcompartments=%s, compartment_id=%s, "
            "time_range=%s, query_hash=%s",
            include_subs,
            compartment_id,
            args.get("time_range"),
            query_hash,
        )

        try:
            result = await self.query_engine.execute(
                query=query_text,
                time_range=args.get("time_range"),
                time_start=args.get("time_start"),
                time_end=args.get("time_end"),
                max_results=args.get("max_results"),
                include_subcompartments=include_subs,
                compartment_id=compartment_id,
                budget_override=budget_override,
            )
        except Exception:
            # Track failure before re-raising
            if not self.settings.read_only:
                try:
                    self.user_store.record_failure(query_text)
                except Exception:
                    pass
            raise

        if not self.settings.read_only:
            # Auto-save interesting queries / bump usage for existing ones.
            self.auto_saver.process_successful_query(query_text, result)

            # Track success and preferences.
            try:
                self.user_store.record_success(query_text)
            except Exception:
                pass
            if self.preference_store:
                try:
                    source = self.auto_saver._extract_source(query_text)
                    groupby = self.auto_saver._extract_groupby(query_text)
                    if source and groupby:
                        self.preference_store.track_field_usage(source, groupby)
                    if source and args.get("time_range"):
                        self.preference_store.track_time_range(source, args["time_range"])
                except Exception:
                    pass

        # Use compact formatter for cluster queries
        if self._is_cluster_query(query_text):
            formatted = self._format_cluster_result(result)
            return [{"type": "text", "text": _dumps(formatted, indent=2, default=str)}]

        return [{"type": "text", "text": _dumps(result, indent=2, default=str)}]

    async def _create_log_source_from_sample(self, args: Dict) -> List[Dict]:
        """Create parser/source from sample logs, upload samples, and verify parsing."""
        result = await self.log_source_builder_tool.create_from_sample(
            source_name=args["source_name"],
            sample_logs=args["sample_logs"],
            log_group_id=args["log_group_id"],
            parser_name=args.get("parser_name"),
            parser_display_name=args.get("parser_display_name"),
            field_mappings=args.get("field_mappings"),
            entity_type=args.get("entity_type", "omc_host_linux"),
            filename=args.get("filename"),
            upload_name=args.get("upload_name"),
            entity_id=args.get("entity_id"),
            timezone=args.get("timezone"),
            log_set=args.get("log_set"),
            char_encoding=args.get("char_encoding", "UTF-8"),
            acknowledge_data_review=args.get("acknowledge_data_review", False),
            overwrite=args.get("overwrite", False),
            format=args.get("format", "json_ndjson"),
            regex_pattern=args.get("regex_pattern"),
            regex_field_keys=args.get("regex_field_keys"),
            verification_time_range=args.get("verification_time_range", "last_30_days"),
            field_check_limit=args.get("field_check_limit", 20),
            poll_attempts=args.get("poll_attempts", 6),
            poll_interval_seconds=args.get("poll_interval_seconds", 10),
        )
        return [{"type": "text", "text": _dumps(result, indent=2, default=str)}]

    @staticmethod
    def _is_cluster_query(query: str) -> bool:
        """Check if query is a cluster command."""
        # Match "| cluster" as a pipe command, ignoring case
        import re
        return bool(re.search(r'\|\s*cluster\b', query, re.IGNORECASE))

    @staticmethod
    def _format_cluster_result(result: Dict) -> Dict:
        """Format cluster results into a compact summary with all real numbers.

        Strips verbose fields (Trend arrays, long samples) while preserving
        every cluster row and all numeric data.
        """
        data = result.get("data", {})
        rows = data.get("rows", [])
        columns = data.get("columns", [])
        metadata = result.get("metadata", {})

        # Build column index map
        col_idx = {col["name"]: i for i, col in enumerate(columns)}

        def _get(row, name, default=None):
            idx = col_idx.get(name)
            if idx is not None and idx < len(row):
                return row[idx]
            return default

        def _clean_sample(sample: str, max_len: int = 80) -> str:
            """Strip cluster template markup and truncate."""
            if not sample:
                return ""
            import re
            # Remove <#v ...>...</#v> markup, keep inner text
            cleaned = re.sub(r'<#v[^>]*>', '', sample)
            cleaned = cleaned.replace('</#v>', '')
            cleaned = ' '.join(cleaned.split())  # normalize whitespace
            if len(cleaned) > max_len:
                cleaned = cleaned[:max_len] + "..."
            return cleaned

        clusters = []
        for row in rows:
            cluster = {
                "id": _get(row, "ID"),
                "count": _get(row, "Count"),
                "log_source": _get(row, "Log Source"),
                "sample": _clean_sample(_get(row, "Cluster Sample", "")),
                "potential_issue": _get(row, "Potential Issue"),
                "problem_priority": _get(row, "Problem Priority"),
            }
            clusters.append(cluster)

        # Sort by count descending
        clusters.sort(key=lambda c: c.get("count") or 0, reverse=True)

        total_logs = sum(c.get("count") or 0 for c in clusters)

        return {
            "total_clusters": len(clusters),
            "total_log_records": total_logs,
            "metadata": metadata,
            "clusters": clusters,
        }

    async def _run_saved_search(self, args: Dict) -> List[Dict]:
        """Run a saved search."""
        search_id = args.get("id")
        search_name = args.get("name")

        if not search_id and not search_name:
            return [{"is_error": True, "type": "text", "text": _dumps({
                "status": "error",
                "error_code": "MISSING_ARGUMENT",
                "message": "run_saved_search requires either `name` or `id`.",
                "next_step": "Call list_saved_searches to see available searches, "
                             "then retry with name=<display_name> or id=<ocid>.",
            }, indent=2)}]

        if not search_id and search_name:
            search = await self.saved_search.get_search_by_name(search_name)
            if search:
                search_id = search.get("id")

        if not search_id:
            return [{"is_error": True, "type": "text", "text": _dumps({
                "status": "error",
                "error_code": "NOT_FOUND",
                "message": f"No saved search found with name={search_name!r}.",
                "next_step": "Call list_saved_searches to see valid names, "
                             "or pass the OCID via the `id` argument.",
            }, indent=2)}]

        saved = await self.saved_search.get_search_by_id(search_id)
        query = saved.get("query", "")

        if not query:
            return [{"type": "text", "text": "Saved search has no query defined", "is_error": True}]

        result = await self.query_engine.execute(
            query=query, time_range="last_1_hour"
        )
        return [{"type": "text", "text": _dumps(result, indent=2, default=str)}]

    async def _run_batch_queries(self, args: Dict) -> List[Dict]:
        """Run batch queries."""
        results = await self.query_engine.execute_batch(
            args["queries"],
            include_subcompartments=args.get("include_subcompartments", True),
            compartment_id=args.get("compartment_id"),
        )
        # Auto-save interesting queries from batch results
        if not self.settings.read_only:
            for q_spec, r in zip(args["queries"], results):
                success = bool(r.get("success"))
                if success:
                    self.auto_saver.process_successful_query(q_spec["query"], r["result"])
                self._record_query_outcome(q_spec["query"], success)
        response = self._json_response(results)
        if results and all(item.get("success") is False for item in results):
            response[0]["is_error"] = True
        return response

    def _record_query_outcome(self, query: str, success: bool) -> None:
        """Keep personal learning separate from successful tool delivery."""
        if self.settings.read_only:
            return
        try:
            if success:
                self.user_store.record_success(query)
            else:
                self.user_store.record_failure(query)
        except Exception:
            pass

    async def _diff_time_windows(self, args: Dict) -> List[Dict]:
        """Run diff_time_windows. Catches budget breaches and returns them as a
        structured payload instead of letting the generic exception path
        stringify them — A1 relies on this shape."""
        try:
            result = await self.diff_tool.run(
                query=args["query"],
                current_window=args["current_window"],
                comparison_window=args["comparison_window"],
                dimensions=args.get("dimensions"),
            )
        except BudgetExceededError as e:
            payload = {
                "status": "budget_exceeded",
                "error": str(e),
                "partial": None,
                "budget": self._budget_tracker.snapshot().to_dict(),
            }
            return [{"type": "text", "is_error": True, "text": _dumps(payload, indent=2, default=str)}]
        return [{"type": "text", "text": _dumps(result, indent=2, default=str)}]

    async def _pivot_on_entity(self, args: Dict) -> List[Dict]:
        """Run pivot_on_entity. Catches BudgetExceededError and ValueError and
        returns them as structured payloads rather than letting the generic
        exception path stringify them."""
        try:
            result = await self.pivot_tool.run(
                entity_type=args["entity_type"],
                entity_value=args["entity_value"],
                time_range=args["time_range"],
                sources=args.get("sources"),
                max_rows_per_source=args.get("max_rows_per_source", 100),
                field_name=args.get("field_name"),
            )
        except BudgetExceededError as e:
            # Budget exceeded during source discovery; per-source partial results
            # are handled inside PivotTool._query_sources and never reach here.
            payload = {
                "status": "budget_exceeded",
                "error": str(e),
                "partial": None,
                "budget": self._budget_tracker.snapshot().to_dict(),
            }
            return [{"type": "text", "is_error": True, "text": _dumps(payload, indent=2, default=str)}]
        except ValueError as e:
            return [{"is_error": True, "type": "text", "text": _dumps(
                {"status": "error", "error": str(e)}, indent=2
            )}]
        return [{"type": "text", "text": _dumps(result, indent=2, default=str)}]

    async def _ingestion_health(self, args: Dict) -> List[Dict]:
        """Run ingestion_health. Catch budget breaches and return them as a
        structured payload instead of letting the generic exception path
        stringify them — keeps the shape consistent with A2/A4."""
        try:
            result = await self.ingestion_health_tool.run(
                compartment_id=args.get("compartment_id"),
                sources=args.get("sources"),
                severity_filter=args.get("severity_filter", "warn"),
            )
        except BudgetExceededError as e:
            payload = {
                "status": "budget_exceeded",
                "error": str(e),
                "partial": None,
                "budget": self._budget_tracker.snapshot().to_dict(),
            }
            return [{"type": "text", "is_error": True, "text": _dumps(payload, indent=2, default=str)}]
        return [{"type": "text", "text": _dumps(result, indent=2, default=str)}]

    async def _parser_failure_triage(self, args: Dict) -> List[Dict]:
        """Run parser_failure_triage. BudgetExceededError returns structured payload."""
        try:
            top_n = int(args.get("top_n", 20))
        except (TypeError, ValueError):
            return [{"is_error": True, "type": "text", "text": _dumps(
                {"status": "error", "error": "top_n must be an integer"}, indent=2
            )}]
        # Logan's LIMIT clause accepts 0..50000; zero is valid but useless, so
        # reject anything outside [1, 50000] at the handler rather than let it
        # reach the engine and come back as an opaque 400.
        if top_n < 1 or top_n > 50000:
            return [{"is_error": True, "type": "text", "text": _dumps(
                {"status": "error", "error": "top_n must be between 1 and 50000"},
                indent=2,
            )}]
        try:
            result = await self.parser_triage_tool.run(
                time_range=args.get("time_range", "last_24_hours"),
                top_n=top_n,
            )
        except BudgetExceededError as e:
            payload = {
                "status": "budget_exceeded",
                "error": str(e),
                "partial": None,
                "budget": self._budget_tracker.snapshot().to_dict(),
            }
            return [{"type": "text", "is_error": True, "text": _dumps(payload, indent=2, default=str)}]
        return [{"type": "text", "text": _dumps(result, indent=2, default=str)}]

    async def _investigate_incident(self, args: Dict) -> List[Dict]:
        """Route to InvestigateIncidentTool. Partial reports forward verbatim;
        the orchestrator catches BudgetExceededError internally, so the handler
        does NOT wrap in the generic {status: "budget_exceeded"} shape."""
        report, error = await self._run_investigation(args)
        if error is not None:
            return [{"is_error": True, "type": "text", "text": _dumps(error, indent=2)}]
        return [{"type": "text", "text": _dumps(report, indent=2, default=str)}]

    async def _run_investigation(self, args: Dict) -> tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        query = args.get("query")
        if not query or not isinstance(query, str):
            return None, {"status": "error", "error": "query is required and must be a string"}
        try:
            top_k = int(args.get("top_k", 3))
        except (TypeError, ValueError):
            return None, {"status": "error", "error": "top_k must be an integer"}
        if top_k < 1 or top_k > 10:
            return None, {
                "status": "error",
                "error": "top_k must be between 1 and 10",
            }
        focus_sources = args.get("focus_sources")
        if focus_sources is not None and (
            not isinstance(focus_sources, list)
            or any(not isinstance(source, str) for source in focus_sources)
        ):
            return None, {
                "status": "error",
                "error": "focus_sources must be a list of log source names",
            }
        mode = args.get("mode", "standard")
        if mode not in ("quick", "standard", "deep"):
            return None, {
                "status": "error",
                "error": "mode must be one of: quick, standard, deep",
            }
        try:
            report = await self.investigate_tool.run(
                query=query,
                time_range=args.get("time_range", "last_1_hour"),
                top_k=top_k,
                compartment_id=args.get("compartment_id"),
                focus_sources=focus_sources,
                mode=mode,
            )
        except Exception as e:
            return None, {"status": "error", "error": str(e)}
        return report, None

    async def _investigate_and_generate_report(self, args: Dict) -> List[Dict]:
        investigation, error = await self._run_investigation(args)
        if error is not None:
            return [{"is_error": True, "type": "text", "text": _dumps(error, indent=2)}]

        try:
            report = self.report_generator.generate(
                investigation=investigation or {},
                output_format=args.get("format", "both"),
                include_sections=args.get("include_sections"),
                summary_length=args.get("summary_length", "standard"),
                title=args.get("title"),
            )
        except ReportGenerationError as e:
            return self._error_response("invalid_report_options", str(e))

        next_required_action = self._attach_report_delivery_state(report)
        try:
            stored = self.report_store.save(report)
        except ReportStoreError as e:
            return self._error_response("report_persistence_failed", str(e))

        report["artifacts"] = stored["artifacts"]
        report["metadata"] = stored["metadata"]
        report["next_required_action"] = next_required_action

        payload = {
            "status": "report_generated",
            "investigation": investigation,
            "report": report,
            "delivery_options": self._report_delivery_options_payload(),
            "next_required_action": next_required_action,
        }
        return [{"type": "text", "text": _dumps(payload, indent=2, default=str)}]

    async def _generate_incident_report(self, args: Dict) -> List[Dict]:
        investigation = args.get("investigation")
        if not isinstance(investigation, dict):
            return self._error_response(
                "missing_investigation",
                "investigation is required and must be an object",
            )

        try:
            report = self.report_generator.generate(
                investigation=investigation,
                output_format=args.get("format", "both"),
                include_sections=args.get("include_sections"),
                summary_length=args.get("summary_length", "standard"),
                title=args.get("title"),
            )
        except ReportGenerationError as e:
            return self._error_response("invalid_report_options", str(e))

        next_required_action = self._attach_report_delivery_state(report)
        try:
            stored = self.report_store.save(report)
        except ReportStoreError as e:
            return self._error_response("report_persistence_failed", str(e))

        report["artifacts"] = stored["artifacts"]
        report["metadata"] = stored["metadata"]
        payload = dict(report)
        payload["delivery_options"] = self._report_delivery_options_payload()
        payload["next_required_action"] = next_required_action
        return self._json_response(payload)

    def _attach_report_delivery_state(self, report: Dict[str, Any]) -> Dict[str, Any]:
        metadata = report.setdefault("metadata", {})
        if not isinstance(metadata, dict):
            metadata = {}
            report["metadata"] = metadata
        topic = self._saved_report_email_topic() or self._configured_report_email_topic()
        title = metadata.get("title") or report.get("title") or "Incident Report"
        topic_label = None
        if topic:
            topic_label = topic.get("name") or topic.get("topic_id") or topic.get("id")
        prompt = (
            f"Send report '{title}' to OCI Notifications topic '{topic_label}'?"
            if topic_label
            else f"Choose an OCI Notifications topic before sending report '{title}'."
        )
        state = {
            "status": "pending_user_confirmation",
            "channel": "email",
            "provider": "oci_notifications",
            "suggested_topic": topic,
            "last_delivery_attempt": None,
        }
        metadata["delivery_state"] = state
        next_required_action = {
            "status": "awaiting_delivery_decision",
            "action": "confirm_or_skip_email_delivery",
            "channel": "email",
            "provider": "oci_notifications",
            "confirmation_prompt": prompt,
            "suggested_topic": topic,
        }
        metadata["next_required_action"] = next_required_action
        return next_required_action

    async def _get_incident_report(self, args: Dict) -> List[Dict]:
        report_id = str(args.get("report_id", ""))
        try:
            report = self.report_store.get(report_id)
        except InvalidReportIdError as e:
            return self._error_response("invalid_report_id", str(e))
        except ReportNotFoundError as e:
            return self._error_response("report_not_found", str(e))
        except ReportStoreCorruptError as e:
            return self._error_response("report_store_corrupt", str(e))
        except ReportStoreError as e:
            return self._error_response("report_store_error", str(e))
        return self._json_response(report)

    async def _list_incident_reports(self, args: Dict) -> List[Dict]:
        limit = args.get("limit", 20)
        if isinstance(limit, bool) or not isinstance(limit, int):
            return self._error_response(
                "invalid_limit",
                "limit must be an integer; valid values are clamped to 1..100",
            )
        try:
            reports = self.report_store.list(limit=limit)
        except ReportStoreError as e:
            return self._error_response("report_store_error", str(e))
        return self._json_response(reports)

    async def _get_report_delivery_options(self, args: Dict) -> List[Dict]:
        payload = {"status": "ok", **self._report_delivery_options_payload()}
        return self._json_response(payload)

    async def _prepare_report_delivery(self, args: Dict) -> List[Dict]:
        report_id = str(args.get("report_id", ""))
        channel = args.get("channel", "email")
        if channel != "email":
            return self._error_response(
                "unsupported_delivery_channel",
                "prepare_report_delivery currently supports only email",
            )
        try:
            stored = self.report_store.get(report_id)
        except InvalidReportIdError as e:
            return self._error_response("invalid_report_id", str(e))
        except ReportNotFoundError as e:
            return self._error_response("report_not_found", str(e))
        except ReportStoreCorruptError as e:
            return self._error_response("report_store_corrupt", str(e))
        except ReportStoreError as e:
            return self._error_response("report_store_error", str(e))

        recipients, topic = self._report_email_recipients(["email"], args.get("recipients"))
        token = secrets.token_urlsafe(24)
        metadata = stored.get("metadata") or {}
        title = metadata.get("title") or "Incident Report"
        topic_label = (topic or {}).get("name") or recipients.get("email_topic_ocid") or "configured email topic"
        prompt = f"Send report '{title}' to OCI Notifications topic '{topic_label}'?"
        delivery_state = {
            "status": "awaiting_final_confirmation",
            "channel": "email",
            "provider": "oci_notifications",
            "selected_topic": topic,
            "recipients": {
                "email_topic_ocid": recipients.get("email_topic_ocid"),
                "email_topic_name": recipients.get("email_topic_name", ""),
                "email_topic_compartment_id": recipients.get("email_topic_compartment_id", ""),
            },
            "confirmation_token": token,
            "confirmation_prompt": prompt,
            "prepared_at": datetime.now(timezone.utc).isoformat(),
            "last_delivery_attempt": None,
        }
        next_required_action = {
            "status": "awaiting_final_confirmation",
            "action": "confirm_email_delivery",
            "channel": "email",
            "provider": "oci_notifications",
            "confirmation_prompt": prompt,
            "selected_topic": topic,
        }
        try:
            updated = self.report_store.update_metadata(
                report_id,
                {
                    "delivery_state": delivery_state,
                    "next_required_action": next_required_action,
                },
            )
        except ReportStoreError as e:
            return self._error_response("report_store_error", str(e))

        return self._json_response({
            "status": "awaiting_final_confirmation",
            "report_id": report_id,
            "channel": "email",
            "confirmation_token": token,
            "confirmation_prompt": prompt,
            "selected_topic": topic,
            "metadata_path": updated["metadata_path"],
        })

    async def _list_notification_topics(self, args: Dict) -> List[Dict]:
        try:
            topics = await self.oci_client.list_notification_topics(
                compartment_id=args.get("compartment_id"),
                include_subcompartments=args.get("include_subcompartments", True),
                lifecycle_state=args.get("lifecycle_state"),
            )
        except Exception as e:
            return self._error_response("notification_topic_list_failed", str(e))

        return self._json_response({
            "status": "ok",
            "count": len(topics),
            "topics": topics,
        })

    def _resolve_report_for_delivery(
        self,
        report: Dict[str, Any],
    ) -> tuple[Dict[str, Any] | None, str | None, str | None]:
        has_markdown = bool(str(report.get("markdown") or "").strip())
        has_report_id = bool(str(report.get("report_id") or "").strip())

        if has_markdown and has_report_id:
            return None, "conflicting_report_inputs", (
                "Use either report.markdown or report.report_id, not both."
            )
        if not has_markdown and not has_report_id:
            return None, "missing_report", (
                "report.markdown or report.report_id is required."
            )
        if has_markdown:
            return dict(report), None, None

        report_id = str(report.get("report_id"))
        try:
            stored = self.report_store.get(report_id)
        except InvalidReportIdError as e:
            return None, "invalid_report_id", str(e)
        except ReportNotFoundError as e:
            return None, "report_not_found", str(e)
        except ReportStoreCorruptError as e:
            return None, "report_store_corrupt", str(e)
        except ReportStoreError as e:
            return None, "report_store_error", str(e)

        resolved = dict(report)
        resolved["markdown"] = stored["markdown"]
        resolved["metadata"] = stored["metadata"]
        resolved["markdown_path"] = stored["markdown_path"]
        resolved["html_path"] = stored["html_path"]
        resolved["metadata_path"] = stored["metadata_path"]
        title = stored["metadata"].get("title")
        current_title = resolved.get("title")
        if (
            (current_title is None or (isinstance(current_title, str) and not current_title.strip()))
            and isinstance(title, str)
            and title.strip()
        ):
            resolved["title"] = title
        return resolved, None, None

    async def _deliver_report(self, args: Dict) -> List[Dict]:
        raw_report = args.get("report")
        if not isinstance(raw_report, dict):
            return self._error_response("missing_report", "report must be an object")

        report, error_code, message = self._resolve_report_for_delivery(raw_report)
        if error_code:
            return self._error_response(error_code, message or "")

        channels = args.get("channels", ["telegram"])
        recipients_arg = args.get("recipients")
        if self._email_channel_requested(channels):
            error = self._validate_email_delivery_confirmation(
                raw_report=raw_report,
                resolved_report=report,
                token=args.get("delivery_confirmation_token"),
                recipients=recipients_arg,
            )
            if error:
                return error
            recipients_arg = self._recipients_from_delivery_state(report, recipients_arg)

        recipients, email_topic = self._report_email_recipients(channels, recipients_arg)
        email_report_id = (
            str(raw_report["report_id"])
            if self._email_channel_requested(channels) and raw_report.get("report_id")
            else None
        )
        try:
            result = await self.report_delivery_service.deliver(
                report=report,
                channels=channels,
                recipients=recipients,
                output_format=args.get("format", "pdf"),
                title=args.get("title"),
            )
        except ReportDeliveryError as e:
            if email_report_id:
                self._record_email_delivery_attempt(
                    email_report_id,
                    {
                        "status": "failed",
                        "error_code": getattr(e, "code", "invalid_delivery_options"),
                        "error": str(e),
                    },
                )
            return self._error_response(
                getattr(e, "code", "invalid_delivery_options"),
                str(e),
            )

        saved_topic = await self._remember_report_email_topic_after_success(result, email_topic)
        if email_topic or saved_topic:
            result = dict(result)
            result["delivery_preferences"] = {
                "email_topic": saved_topic or email_topic,
            }

        if email_report_id:
            self._record_email_delivery_attempt(email_report_id, result)

        return self._operation_response(result)

    def _validate_email_delivery_confirmation(
        self,
        *,
        raw_report: Dict[str, Any],
        resolved_report: Dict[str, Any],
        token: Any,
        recipients: Optional[Dict[str, Any]] = None,
    ) -> Optional[List[Dict]]:
        report_id = raw_report.get("report_id")
        if not isinstance(report_id, str) or not report_id.strip():
            return self._error_response(
                "email_delivery_requires_stored_report",
                "Email delivery requires a stored report_id prepared with prepare_report_delivery.",
            )
        delivery_state = (resolved_report.get("metadata") or {}).get("delivery_state", {})
        expected = delivery_state.get("confirmation_token")
        status = delivery_state.get("status")
        if not expected or status != "awaiting_final_confirmation":
            return self._error_response(
                "email_delivery_confirmation_required",
                "Call prepare_report_delivery first and ask the user for final confirmation.",
            )
        if not isinstance(token, str) or token != expected:
            return self._error_response(
                "email_delivery_confirmation_required",
                "Valid delivery_confirmation_token from prepare_report_delivery is required.",
            )
        mismatch = self._email_delivery_recipient_mismatch(delivery_state, recipients)
        if mismatch:
            prepared_topic, requested_topic = mismatch
            return self._error_response(
                "email_delivery_recipient_mismatch",
                "Email delivery recipient changed after prepare_report_delivery. "
                "Call prepare_report_delivery again for the new topic before sending.",
                prepared_email_topic_ocid=prepared_topic,
                requested_email_topic_ocid=requested_topic,
            )
        return None

    def _email_delivery_recipient_mismatch(
        self,
        delivery_state: Dict[str, Any],
        recipients: Optional[Dict[str, Any]],
    ) -> Optional[tuple[str, str]]:
        if not isinstance(recipients, dict):
            return None
        requested_topic = recipients.get("email_topic_ocid")
        if not requested_topic:
            return None
        stored_recipients = delivery_state.get("recipients") or {}
        selected_topic = delivery_state.get("selected_topic") or {}
        prepared_topic = stored_recipients.get("email_topic_ocid") or selected_topic.get("topic_id")
        if requested_topic == prepared_topic:
            return None
        return str(prepared_topic or ""), str(requested_topic)

    def _recipients_from_delivery_state(
        self,
        report: Dict[str, Any],
        recipients: Optional[Dict[str, str]],
    ) -> Optional[Dict[str, str]]:
        merged = dict(recipients or {})
        state = (report.get("metadata") or {}).get("delivery_state") or {}
        stored_recipients = state.get("recipients") or {}
        selected_topic = state.get("selected_topic") or {}
        prepared_topic = stored_recipients.get("email_topic_ocid") or selected_topic.get("topic_id")
        if prepared_topic:
            merged["email_topic_ocid"] = prepared_topic
        for key in ("email_topic_name", "email_topic_compartment_id"):
            if stored_recipients.get(key):
                merged[key] = stored_recipients[key]
        if selected_topic.get("source"):
            merged["email_topic_source"] = selected_topic["source"]
        if selected_topic.get("name") and not merged.get("email_topic_name"):
            merged["email_topic_name"] = selected_topic["name"]
        if selected_topic.get("compartment_id") and not merged.get("email_topic_compartment_id"):
            merged["email_topic_compartment_id"] = selected_topic["compartment_id"]
        return merged

    def _record_email_delivery_attempt(self, report_id: str, result: Dict[str, Any]) -> None:
        status = "sent" if self._email_delivery_sent(result) else "failed"
        last_attempt = {
            "status": result.get("status"),
            "attempted_at": datetime.now(timezone.utc).isoformat(),
        }
        if result.get("error_code"):
            last_attempt["error_code"] = result["error_code"]
        if result.get("error"):
            last_attempt["error"] = result["error"]
        delivery_state = {
            "status": status,
            "channel": "email",
            "provider": "oci_notifications",
            "confirmation_token": None,
            "last_delivery_attempt": last_attempt,
        }
        next_required_action = {
            "status": "completed",
            "action": "none",
            "channel": "email",
            "provider": "oci_notifications",
        }
        if status == "failed":
            next_required_action = {
                "status": "delivery_failed",
                "action": "prepare_report_delivery",
                "channel": "email",
                "provider": "oci_notifications",
                "message": (
                    "Email delivery failed. Call prepare_report_delivery to create a new "
                    "confirmation token before retrying."
                ),
            }
            if result.get("error_code"):
                next_required_action["error_code"] = result["error_code"]
            if result.get("error"):
                next_required_action["error"] = result["error"]
        try:
            self.report_store.update_metadata(
                report_id,
                {
                    "delivery_state": delivery_state,
                    "next_required_action": next_required_action,
                },
            )
        except ReportStoreError:
            logger.warning("failed to update report delivery state", exc_info=True)

    def _report_delivery_options_payload(self) -> Dict[str, Any]:
        return {
            "email": {
                "provider": "oci_notifications",
                "channel": "email",
                "requires_user_confirmation": True,
                "saved_topic": self._saved_report_email_topic(),
                "configured_default": self._configured_report_email_topic(),
                "workflow": [
                    "Ask the user whether to deliver the report by OCI Notifications email.",
                    "If a saved topic exists, ask whether to reuse it.",
                    "If the user wants a different topic, call list_notification_topics and ask which topic to use.",
                    "Call prepare_report_delivery with the selected topic and show its confirmation_prompt.",
                    "Only after final confirmation, call deliver_report with channel email and delivery_confirmation_token.",
                ],
            }
        }

    def _saved_report_email_topic(self) -> Optional[Dict[str, Any]]:
        if not self.preference_store:
            return None
        pref = self.preference_store.get(REPORT_EMAIL_TOPIC_PREFERENCE_KEY)
        if not pref:
            return None
        raw = pref.get("resolved_value")
        data: Dict[str, Any]
        try:
            loaded = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError):
            loaded = raw
        if isinstance(loaded, dict):
            data = dict(loaded)
        elif isinstance(loaded, str) and loaded:
            data = {"topic_id": loaded}
        else:
            return None
        topic = self._normalize_report_email_topic(data, source="user_preference")
        if topic:
            topic["last_used"] = pref.get("last_used")
        return topic

    def _configured_report_email_topic(self) -> Optional[Dict[str, Any]]:
        topic_id = self.settings.notifications.ons.default_topic_ocid
        if not topic_id:
            return None
        return {
            "topic_id": topic_id,
            "name": "",
            "compartment_id": "",
            "lifecycle_state": "",
            "source": "server_config",
        }

    def _report_email_recipients(
        self,
        channels: Any,
        recipients: Optional[Dict[str, str]],
    ) -> tuple[Dict[str, str], Optional[Dict[str, Any]]]:
        effective_recipients = dict(recipients or {})
        if not self._email_channel_requested(channels):
            return effective_recipients, None

        explicit_topic = effective_recipients.get("email_topic_ocid")
        if explicit_topic:
            return effective_recipients, {
                "topic_id": explicit_topic,
                "name": effective_recipients.get("email_topic_name", ""),
                "compartment_id": effective_recipients.get("email_topic_compartment_id", ""),
                "lifecycle_state": "",
                "source": effective_recipients.get("email_topic_source", "explicit"),
            }

        saved = self._saved_report_email_topic()
        if saved:
            effective_recipients["email_topic_ocid"] = saved["topic_id"]
            return effective_recipients, saved

        configured = self._configured_report_email_topic()
        if configured:
            effective_recipients["email_topic_ocid"] = configured["topic_id"]
            return effective_recipients, configured

        return effective_recipients, None

    def _email_channel_requested(self, channels: Any) -> bool:
        if channels is None:
            channels = ["telegram"]
        return isinstance(channels, list) and "email" in channels

    async def _remember_report_email_topic_after_success(
        self,
        result: Dict[str, Any],
        topic: Optional[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        if not topic or not self.preference_store or not self._email_delivery_sent(result):
            return None
        topic_id = topic.get("topic_id")
        if not topic_id:
            return None

        details = dict(topic)
        get_topic = getattr(self.oci_client, "get_topic", None)
        if get_topic is not None:
            try:
                fetched = await get_topic(topic_id)
                if isinstance(fetched, dict):
                    details.update(fetched)
            except Exception as e:
                logger.debug("Could not fetch ONS topic details for preference: %s", e)

        details["last_success_at"] = datetime.now(timezone.utc).isoformat()
        normalized = self._normalize_report_email_topic(
            details,
            source=topic.get("source", "delivery_success"),
        )
        if not normalized:
            return None
        normalized["last_success_at"] = details["last_success_at"]
        self.preference_store.remember(
            REPORT_EMAIL_TOPIC_PREFERENCE_KEY,
            json.dumps(normalized, sort_keys=True),
        )
        return normalized

    def _email_delivery_sent(self, result: Dict[str, Any]) -> bool:
        for row in result.get("delivered", []):
            if row.get("channel") == "email" and row.get("status") == "sent":
                return True
        return False

    def _normalize_report_email_topic(
        self,
        data: Dict[str, Any],
        *,
        source: str,
    ) -> Optional[Dict[str, Any]]:
        topic_id = data.get("topic_id") or data.get("id") or data.get("topic_ocid")
        if not topic_id:
            return None
        return {
            "topic_id": topic_id,
            "name": data.get("name", ""),
            "compartment_id": data.get("compartment_id", ""),
            "lifecycle_state": data.get("lifecycle_state", ""),
            "source": source,
        }

    async def _why_did_this_fire(self, args: Dict) -> List[Dict]:
        """Run why_did_this_fire with structured validation and budget errors."""
        alarm_ocid = args.get("alarm_ocid")
        if not alarm_ocid or not isinstance(alarm_ocid, str):
            return [{"is_error": True, "type": "text", "text": _dumps(
                {"status": "error", "error": "alarm_ocid is required and must be a string"},
                indent=2,
            )}]
        fire_time = args.get("fire_time")
        if not fire_time or not isinstance(fire_time, str):
            return [{"is_error": True, "type": "text", "text": _dumps(
                {"status": "error", "error": "fire_time is required and must be an ISO-8601 string"},
                indent=2,
            )}]
        window_before_seconds = args.get("window_before_seconds")
        if window_before_seconds is not None:
            try:
                window_before_seconds = int(window_before_seconds)
            except (TypeError, ValueError):
                return [{"is_error": True, "type": "text", "text": _dumps(
                    {"status": "error", "error": "window_before_seconds must be an integer"},
                    indent=2,
                )}]
            if window_before_seconds < 1:
                return [{"is_error": True, "type": "text", "text": _dumps(
                    {"status": "error", "error": "window_before_seconds must be >= 1"},
                    indent=2,
                )}]
        try:
            window_after_seconds = int(args.get("window_after_seconds", 60))
        except (TypeError, ValueError):
            return [{"is_error": True, "type": "text", "text": _dumps(
                {"status": "error", "error": "window_after_seconds must be an integer"},
                indent=2,
            )}]
        if window_after_seconds < 0:
            return [{"is_error": True, "type": "text", "text": _dumps(
                {"status": "error", "error": "window_after_seconds must be >= 0"},
                indent=2,
            )}]
        try:
            result = await self.why_did_this_fire_tool.run(
                alarm_ocid=alarm_ocid,
                fire_time=fire_time,
                window_before_seconds=window_before_seconds,
                window_after_seconds=window_after_seconds,
            )
        except BudgetExceededError as e:
            payload = {
                "status": "budget_exceeded",
                "error": str(e),
                "partial": None,
                "budget": self._budget_tracker.snapshot().to_dict(),
            }
            return [{"type": "text", "is_error": True, "text": _dumps(payload, indent=2, default=str)}]
        except ValueError as e:
            return [{"is_error": True, "type": "text", "text": _dumps(
                {"status": "error", "error": str(e)}, indent=2
            )}]
        return [{"type": "text", "text": _dumps(result, indent=2, default=str)}]

    async def _trace_request_id(self, args: Dict) -> List[Dict]:
        """Run trace_request_id with structured validation and budget errors."""
        request_id = args.get("request_id")
        if not request_id or not isinstance(request_id, str):
            return [{"is_error": True, "type": "text", "text": _dumps(
                {
                    "status": "error",
                    "error_code": "missing_request_id",
                    "error": "request_id is required and must be a string",
                },
                indent=2,
            )}]

        time_range = args.get("time_range")
        if not isinstance(time_range, dict) or not time_range:
            return [{"is_error": True, "type": "text", "text": _dumps(
                {
                    "status": "error",
                    "error_code": "invalid_time_range",
                    "error": "time_range is required and must be an object",
                },
                indent=2,
            )}]

        id_fields = args.get("id_fields")
        if id_fields is not None and (
            not isinstance(id_fields, list)
            or any(not isinstance(value, str) or not value.strip() for value in id_fields)
        ):
            return [{"is_error": True, "type": "text", "text": _dumps(
                {
                    "status": "error",
                    "error_code": "invalid_id_fields",
                    "error": "id_fields must be a list of non-empty strings",
                },
                indent=2,
            )}]

        try:
            result = await self.trace_request_id_tool.run(
                request_id=request_id,
                time_range=time_range,
                id_fields=id_fields,
            )
        except BudgetExceededError as e:
            payload = {
                "status": "budget_exceeded",
                "error": str(e),
                "partial": None,
                "budget": self._budget_tracker.snapshot().to_dict(),
            }
            return [{"type": "text", "is_error": True, "text": _dumps(payload, indent=2, default=str)}]
        return [{"type": "text", "text": _dumps(result, indent=2, default=str)}]

    async def _find_rare_events(self, args: Dict) -> List[Dict]:
        """Run find_rare_events with structured validation and budget errors."""
        source = args.get("source")
        if not source or not isinstance(source, str):
            return [{"is_error": True, "type": "text", "text": _dumps(
                {
                    "status": "error",
                    "error_code": "missing_source",
                    "error": "source is required and must be a string",
                },
                indent=2,
            )}]

        field = args.get("field")
        if not field or not isinstance(field, str):
            return [{"is_error": True, "type": "text", "text": _dumps(
                {
                    "status": "error",
                    "error_code": "missing_field",
                    "error": "field is required and must be a string",
                },
                indent=2,
            )}]

        time_range = args.get("time_range")
        if not isinstance(time_range, dict) or not time_range:
            return [{"is_error": True, "type": "text", "text": _dumps(
                {
                    "status": "error",
                    "error_code": "invalid_time_range",
                    "error": "time_range is required and must be an object",
                },
                indent=2,
            )}]

        try:
            rarity_threshold_percentile = float(args.get("rarity_threshold_percentile", 5.0))
        except (TypeError, ValueError):
            return [{"is_error": True, "type": "text", "text": _dumps(
                {
                    "status": "error",
                    "error_code": "invalid_rarity_threshold_percentile",
                    "error": "rarity_threshold_percentile must be a positive number",
                },
                indent=2,
            )}]
        if rarity_threshold_percentile <= 0 or rarity_threshold_percentile > 100:
            return [{"is_error": True, "type": "text", "text": _dumps(
                {
                    "status": "error",
                    "error_code": "invalid_rarity_threshold_percentile",
                    "error": "rarity_threshold_percentile must be > 0 and <= 100",
                },
                indent=2,
            )}]

        try:
            history_days = int(args.get("history_days", 30))
        except (TypeError, ValueError):
            return [{"is_error": True, "type": "text", "text": _dumps(
                {
                    "status": "error",
                    "error_code": "invalid_history_days",
                    "error": "history_days must be a positive integer",
                },
                indent=2,
            )}]
        if history_days <= 0:
            return [{"is_error": True, "type": "text", "text": _dumps(
                {
                    "status": "error",
                    "error_code": "invalid_history_days",
                    "error": "history_days must be a positive integer",
                },
                indent=2,
            )}]

        try:
            result = await self.find_rare_events_tool.run(
                source=source,
                field=field,
                time_range=time_range,
                rarity_threshold_percentile=rarity_threshold_percentile,
                history_days=history_days,
            )
        except BudgetExceededError as e:
            payload = {
                "status": "budget_exceeded",
                "error": str(e),
                "partial": None,
                "budget": self._budget_tracker.snapshot().to_dict(),
            }
            return [{"type": "text", "is_error": True, "text": _dumps(payload, indent=2, default=str)}]
        return [{"type": "text", "text": _dumps(result, indent=2, default=str)}]

    async def _related_dashboards_and_searches(self, args: Dict) -> List[Dict]:
        """Suggest dashboards, saved searches, and learned queries for a source/entity/field."""
        source = args.get("source")
        entity = args.get("entity")
        field = args.get("field")

        result = await self.related_dashboards_and_searches_tool.run(
            source=source,
            entity=entity,
            field=field,
            user_id=self.user_store.user_id,
        )
        return [{"type": "text", "text": _dumps(result, indent=2, default=str)}]

    async def _visualize(self, args: Dict) -> List[Dict]:
        """Generate visualization."""
        compartment_id, include_subs = self._resolve_scope(args)

        try:
            query_result = await self.query_engine.execute(
                query=args["query"],
                time_range=args.get("time_range", "last_1_hour"),
                time_start=args.get("time_start"),
                time_end=args.get("time_end"),
                include_subcompartments=include_subs,
                compartment_id=compartment_id,
            )
        except Exception:
            self._record_query_outcome(args["query"], False)
            raise

        data = query_result.get("data", {})
        row_count = len(data.get("rows", []))
        col_count = len(data.get("columns", []))
        logger.info(f"Visualize: Query returned {row_count} rows, {col_count} columns")

        # Auto-save interesting queries
        if not self.settings.read_only:
            self.auto_saver.process_successful_query(args["query"], query_result)
        self._record_query_outcome(args["query"], True)

        chart_type = ChartType(args["chart_type"])
        viz_result = self.visualization.generate(
            data=data,
            chart_type=chart_type,
            title=args.get("title"),
        )

        return [
            {
                "type": "image",
                "data": viz_result["image_base64"],
                "mimeType": "image/png",
            },
            {
                "type": "text",
                "text": f"Raw data ({len(viz_result['raw_data'])} records): "
                + _dumps(viz_result["raw_data"][:10], indent=2, default=str),
            },
        ]

    async def _export_results(self, args: Dict) -> List[Dict]:
        """Export query results."""
        compartment_id, include_subs = self._resolve_scope(args)

        try:
            result = await self.query_engine.execute(
                query=args["query"],
                time_range=args.get("time_range", "last_1_hour"),
                time_start=args.get("time_start"),
                time_end=args.get("time_end"),
                include_subcompartments=include_subs,
                compartment_id=compartment_id,
            )
        except Exception:
            self._record_query_outcome(args["query"], False)
            raise

        # Auto-save interesting queries
        if not self.settings.read_only:
            self.auto_saver.process_successful_query(args["query"], result)
        self._record_query_outcome(args["query"], True)

        exported = self.export_service.export(
            data=result["data"], format=args["format"]
        )
        return [{"type": "text", "text": exported}]

    async def _set_compartment(self, args: Dict) -> List[Dict]:
        """Set compartment context and remember the user's choice."""
        new_id = args["compartment_id"]
        if not isinstance(new_id, str) or not new_id.strip():
            raise ValueError("compartment_id must be non-empty")
        self._shared_compartment_id = new_id
        self.oci_client.compartment_id = new_id
        self.settings.log_analytics.default_compartment_id = new_id
        self.cache.clear()

        detail = "session only; config.yaml unchanged"
        if self.preference_store is not None:
            self.preference_store.remember(COMPARTMENT_PREFERENCE_KEY, new_id, confidence=1.0)
            detail = f"remembered for user {self.user_store.user_id}; config.yaml unchanged"

        return [
            {"type": "text", "text": f"Compartment set to: {new_id} ({detail})"}
        ]

    async def _set_namespace(self, args: Dict) -> List[Dict]:
        """Set namespace context."""
        if not isinstance(args["namespace"], str) or not args["namespace"].strip():
            raise ValueError("namespace must be non-empty")
        self.oci_client.namespace = args["namespace"]
        self.cache.clear()
        return [{"type": "text", "text": f"Namespace set to: {args['namespace']}"}]

    async def _get_current_context(self, args: Dict) -> List[Dict]:
        """Get current context."""
        context = {
            "namespace": self.oci_client.namespace,
            "compartment_id": self.oci_client.compartment_id,
            "default_time_range": self.settings.query.default_time_range,
            "max_results": self.settings.query.max_results,
            "services": {
                "log_analytics": {
                    "configured": bool(self.oci_client.namespace and self.oci_client.compartment_id),
                    "client_created": self.oci_client.__dict__.get('_OCILogAnalyticsClient__la_client') is not None,
                    "last_tested": self._logs_last_tested,
                },
                "monitoring": self.metrics_service.readiness(),
            },
        }
        return [{"type": "text", "text": _dumps(context, indent=2)}]

    async def _list_compartments(self, args: Dict) -> List[Dict]:
        """List compartments."""
        compartments = await self.oci_client.list_compartments()
        # Auto-capture to tenancy context (suppressed in read-only mode)
        if not self.settings.read_only:
            self.context_manager.update_compartments(compartments)
        return [{"type": "text", "text": _dumps(compartments, indent=2)}]

    async def _test_connection(self, args: Dict) -> List[Dict]:
        """Probe only requested services while retaining the default logs contract."""
        service = args.get('service', 'logs')
        if service not in ('logs', 'metrics', 'all'):
            return self._error_response('invalid_service', 'Choose logs, metrics or all.')
        if service == 'logs':
            return await self._test_logs_connection(args)
        metrics = await self.metrics_service.check_connection(shared_compartment_id=self._shared_compartment_id)
        if service == 'metrics':
            return metrics_content(metrics.payload, is_error=metrics.is_error)
        logs_content = await self._test_logs_connection(args)
        logs = json.loads(logs_content[0]['text'])
        logs_failed = logs['status'] != 'All systems operational'
        failed = metrics.is_error or logs_failed
        payload = {'status': 'partial' if failed else 'success',
            'services': {'logs': logs, 'metrics': metrics.payload}}
        if failed:
            payload['error'] = {'code': 'service_check_failed'}
        return metrics_content(payload, is_error=failed)

    async def _test_logs_connection(self, args: Dict) -> List[Dict]:
        """Test connection to OCI Log Analytics."""
        result = {
            "status": "unknown",
            "checks": [],
            "context": {},
            "sample_query": None,
        }

        try:
            result["context"] = {
                "namespace": self.oci_client.namespace,
                "compartment_id": self.oci_client.compartment_id,
                "tenancy_id": self.oci_client._config.get("tenancy", "unknown"),
            }
            result["checks"].append({"name": "Configuration loaded", "status": "OK"})

            try:
                compartments = await self.oci_client.list_compartments()
                result["checks"].append({
                    "name": "Identity API (list compartments)",
                    "status": f"OK - Found {len(compartments)} compartments"
                })
            except Exception as e:
                result["checks"].append({
                    "name": "Identity API",
                    "status": f"FAILED - {str(e)[:100]}"
                })

            try:
                sources = await self.oci_client.list_log_sources()
                result["checks"].append({
                    "name": "Log Analytics API (list sources)",
                    "status": f"OK - Found {len(sources)} log sources"
                })
            except Exception as e:
                result["checks"].append({
                    "name": "Log Analytics API",
                    "status": f"FAILED - {str(e)[:100]}"
                })

            try:
                query_result = await self.query_engine.execute(
                    query="* | stats count",
                    time_range="last_1_hour",
                    use_cache=False,
                )
                data = query_result.get("data", {})
                rows = data.get("rows", [])
                count = rows[0][0] if rows and rows[0] else 0
                result["checks"].append({
                    "name": "Query execution",
                    "status": f"OK - {count:,} logs in last hour"
                })
                result["sample_query"] = {
                    "query": "* | stats count",
                    "time_range": "last_1_hour",
                    "result_count": count,
                }
            except Exception as e:
                result["checks"].append({
                    "name": "Query execution",
                    "status": f"FAILED - {str(e)[:100]}"
                })

            failed = [c for c in result["checks"] if "FAILED" in c["status"]]
            if not failed:
                result["status"] = "All systems operational"
            else:
                result["status"] = f"{len(failed)} check(s) failed"

        except Exception as e:
            result["status"] = f"Connection test failed: {str(e)}"

        self._logs_last_tested = {
            'at': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
            'status': 'success' if result['status'] == 'All systems operational' else 'error',
        }
        return [{"type": "text", "text": _dumps(result, indent=2)}]

    async def _find_compartment(self, args: Dict) -> List[Dict]:
        """Find compartment by name using fuzzy matching."""
        search_name = args.get("name", "").lower()

        if not search_name:
            return [{"is_error": True, "type": "text", "text": _dumps({
                "error": "Please provide a compartment name to search for"
            }, indent=2)}]

        try:
            compartments = await self.oci_client.list_compartments()

            matches = []
            for comp in compartments:
                name = comp.get("name", "").lower()
                score = 0

                if name == search_name:
                    score = 100
                elif name.startswith(search_name):
                    score = 80
                elif search_name in name:
                    score = 60
                elif any(word in name for word in search_name.split()):
                    score = 40

                if score > 0:
                    matches.append({
                        "name": comp.get("name"),
                        "id": comp.get("id"),
                        "description": comp.get("description", ""),
                        "match_score": score,
                    })

            matches.sort(key=lambda x: x["match_score"], reverse=True)

            if matches:
                result = {
                    "found": len(matches),
                    "matches": matches[:10],
                    "hint": "Use the 'id' field as compartment_id in your queries",
                }
            else:
                result = {
                    "found": 0,
                    "matches": [],
                    "suggestion": f"No compartments matching '{args.get('name')}'. Use list_compartments to see all available compartments.",
                }

            return [{"type": "text", "text": _dumps(result, indent=2)}]

        except Exception as e:
            return [{"is_error": True, "type": "text", "text": _dumps({
                "error": f"Failed to search compartments: {str(e)}"
            }, indent=2)}]

    async def _get_query_examples(self, args: Dict) -> List[Dict]:
        """Get example queries for common use cases (onboarding surface)."""
        category = args.get("category", "all")
        include_personal = args.get("include_personal", True)
        include_shared = args.get("include_shared", True)
        try:
            limit_per_source = int(args.get("limit_per_source", 5))
        except (TypeError, ValueError):
            limit_per_source = 5
        limit_per_source = max(0, min(limit_per_source, 20))

        entries = self.catalog.for_onboarding(
            include_community_favorites=limit_per_source if include_shared else 0,
            user_id=self.user_store.user_id if include_personal else None,
            include_personal=limit_per_source if include_personal else 0,
            category=category,
        )
        examples: Dict[str, List[Dict[str, Any]]] = {}
        for e in entries:
            example = {
                "name": e.name,
                "query": e.query,
                "description": e.description,
                "source": e.source.value,
            }
            if e.source.value == "shared":
                example.update(user_count=e.user_count, success_count=e.success_count)
            examples.setdefault(e.category, []).append(example)

        if category == "all":
            result = {
                "categories": list(examples.keys()),
                "examples": examples,
                "tip": "Use these as starting points. Modify the queries based on your specific log sources and fields.",
            }
        elif category in examples:
            result = {
                "category": category,
                "examples": examples[category],
            }
        else:
            result = {
                "error": f"Unknown category '{category}'",
                "available": list(examples.keys()),
            }

        return [{"type": "text", "text": _dumps(result, indent=2)}]

    async def _get_log_summary(self, args: Dict) -> List[Dict]:
        """Get summary of available log data."""
        time_range = args.get("time_range", "last_24_hours")
        compartment_id, include_subs = self._resolve_scope(args)

        try:
            result = await self.query_engine.execute(
                query="* | stats count by 'Log Source' | sort -count",
                time_range=time_range,
                include_subcompartments=include_subs,
                compartment_id=compartment_id,
                use_cache=False,
            )

            data = result.get("data", {})
            rows = data.get("rows", [])
            columns = data.get("columns", [])

            sources_with_data = []
            total_logs = 0

            source_idx = 0
            count_idx = 1
            for i, col in enumerate(columns):
                if col.get("name") == "Log Source":
                    source_idx = i
                elif col.get("name") == "count":
                    count_idx = i

            for row in rows:
                if len(row) > max(source_idx, count_idx):
                    source_name = row[source_idx]
                    count = int(row[count_idx]) if row[count_idx] else 0
                    if count > 0:
                        sources_with_data.append({
                            "source": source_name,
                            "count": count,
                        })
                        total_logs += count

            summary = {
                "time_range": time_range,
                "scope": "tenancy" if args.get("scope") == "tenancy" else "default",
                "compartment_id": result.get("metadata", {}).get("compartment_id", "unknown"),
                "total_logs": total_logs,
                "sources_with_data": len(sources_with_data),
                "top_sources": sources_with_data[:10],
                "recommendation": self._get_summary_recommendation(sources_with_data, total_logs),
            }

            return [{"type": "text", "text": _dumps(summary, indent=2)}]

        except Exception as e:
            return [{"is_error": True, "type": "text", "text": _dumps({
                "error": f"Failed to get log summary: {str(e)}",
                "suggestion": "Try running test_connection first to verify connectivity",
            }, indent=2)}]

    def _get_summary_recommendation(self, sources: list, total: int) -> str:
        """Generate recommendation based on log summary."""
        if total == 0:
            return "No logs found in this time range. Try a longer time range or check scope."
        elif len(sources) == 1:
            return f"Only one log source has data: {sources[0]['source']}. Queries will be focused on this source."
        elif len(sources) > 10:
            return f"You have {len(sources)} active log sources. Consider filtering by 'Log Source' for better performance."
        else:
            top_source = sources[0]['source'] if sources else "N/A"
            return f"Top log source is '{top_source}'. Use list_log_sources to see all available sources."

    async def _setup_confirmation_secret(self, args: Dict) -> List[Dict]:
        """Create the current user's confirmation secret for guarded operations."""
        if self.secret_store.has_secret() and self.secret_store.is_valid():
            return [{"is_error": True, "type": "text", "text": _dumps({
                "status": "already_configured",
                "error": "A confirmation secret is already configured for this user.",
                "message": "Use --reset-secret from the CLI if you need to replace it.",
            }, indent=2)}]

        secret = args["confirmation_secret"]
        confirm = args["confirmation_secret_confirm"]

        if secret != confirm:
            return [{"is_error": True, "type": "text", "text": _dumps({
                "status": "validation_error",
                "error": "The secret and confirmation do not match.",
            }, indent=2)}]

        try:
            self.secret_store.set_secret(secret)
        except ValueError as e:
            return [{"is_error": True, "type": "text", "text": _dumps({
                "status": "validation_error",
                "error": str(e),
            }, indent=2)}]

        user_id = self.user_store.user_id
        if self.audit_logger:
            self.audit_logger.log(
                user=user_id,
                tool="__secret_management",
                args={},
                outcome="secret_set",
            )

        return [{"type": "text", "text": _dumps({
            "status": "configured",
            "message": (
                "Confirmation secret saved. You'll use it to approve destructive "
                "operations such as updating or deleting saved searches, alerts, "
                "or dashboards."
            ),
            "recovery": (
                "If you forget it, it cannot be retrieved. Use --reset-secret to "
                "set a new one."
            ),
        }, indent=2)}]

    # Memory & context tools

    async def _save_learned_query(self, args: Dict) -> List[Dict]:
        """Save a working query for future reference."""
        saved = self.user_store.save_query(
            name=args["name"],
            query=args["query"],
            description=args["description"],
            category=args.get("category", "general"),
            tags=args.get("tags"),
            force=args.get("force", False),
            rename_to=args.get("rename_to"),
            interest_score=max(self.auto_saver.score_query(args["query"]), SINGLE_USER_MIN_INTEREST),
            origin="manual",
        )
        if "collision_warning" in saved:
            return [{"type": "text", "text": _dumps({
                "status": "collision",
                **saved,
            }, indent=2, default=str)}]
        return [{"type": "text", "text": _dumps({
            "status": "saved",
            "query": saved,
            "message": f"Query '{saved['name']}' saved. It will be available in future sessions.",
        }, indent=2, default=str)}]

    async def _update_tenancy_context(self, args: Dict) -> List[Dict]:
        """Update persistent tenancy context."""
        updated = []

        if notes := args.get("notes"):
            for note in notes:
                self.context_manager.add_note(note)
            updated.append(f"Added {len(notes)} note(s)")

        if fields := args.get("confirmed_fields"):
            summary = self.context_manager.update_confirmed_fields(fields)
            updated.append(f"Updated fields: {summary}")

        return [{"type": "text", "text": _dumps({
            "status": "updated",
            "changes": updated,
            "message": "Tenancy context updated. Changes persist across sessions.",
        }, indent=2)}]

    async def _get_preferences(self, args: Dict) -> List[Dict]:
        """Get learned user preferences."""
        if not self.preference_store:
            return [{"is_error": True, "type": "text", "text": _dumps({
                "error": "Preference store not available"
            }, indent=2)}]

        result: Dict[str, Any] = {}
        log_source = args.get("log_source")

        if log_source:
            result["log_source"] = log_source
            result["common_fields"] = self.preference_store.get_common_fields(log_source)
            result["suggested_time_range"] = self.preference_store.suggest_time_range(log_source)
        else:
            result["preferences"] = self.preference_store.list_all()

        return [{"type": "text", "text": _dumps(result, indent=2, default=str)}]

    async def _remember_preference(self, args: Dict) -> List[Dict]:
        """Save a disambiguation preference."""
        if not self.preference_store:
            return [{"is_error": True, "type": "text", "text": _dumps({
                "error": "Preference store not available"
            }, indent=2)}]

        self.preference_store.remember(
            intent_key=args["intent_key"],
            resolved_value=args["resolved_value"],
        )
        return [{"type": "text", "text": _dumps({
            "status": "saved",
            "message": f"Preference '{args['intent_key']}' saved. Will be used in future sessions.",
        }, indent=2)}]


    # ── Alert handlers ─────────────────────────────────────────────────

    async def _create_alert(self, args: Dict) -> List[Dict]:
        result = await self.alarm_service.create_alert(
            display_name=args["display_name"],
            query=args["query"],
            destination_topic_id=args["destination_topic_id"],
            schedule=args.get("schedule", DEFAULT_ALERT_SCHEDULE),
            threshold_value=args.get("threshold_value", 0),
            threshold_operator=args.get("threshold_operator", "gt"),
            severity=args.get("severity", "CRITICAL"),
            compartment_id=args.get("compartment_id"),
        )
        return self._operation_response(result)

    async def _list_alerts(self, args: Dict) -> List[Dict]:
        result = await self.alarm_service.list_alerts(
            compartment_id=args.get("compartment_id")
        )
        return [{"type": "text", "text": _dumps(result, indent=2)}]

    async def _update_alert(self, args: Dict) -> List[Dict]:
        alert_id = args["alert_id"]
        update_kwargs = {k: v for k, v in args.items() if k != "alert_id"}
        result = await self.alarm_service.update_alert(alert_id, **update_kwargs)
        return self._operation_response(result)

    async def _delete_alert(self, args: Dict) -> List[Dict]:
        result = await self.alarm_service.delete_alert(args["alert_id"])
        return self._operation_response(result)

    # ── Saved search CRUD handlers ──────────────────────────────────────

    async def _create_saved_search(self, args: Dict) -> List[Dict]:
        result = await self.saved_search.create_search(
            display_name=args["display_name"],
            query=args["query"],
            description=args.get("description"),
            compartment_id=args.get("compartment_id"),
            category=args.get("category"),
        )
        return self._operation_response(result)

    async def _update_saved_search(self, args: Dict) -> List[Dict]:
        search_id = args["saved_search_id"]
        fields = ("display_name", "query", "description", "category", "visualization_type", "region")
        update_kwargs = {field: args[field] for field in fields if field in args}
        result = await self.saved_search.update_search(search_id, **update_kwargs)
        return self._operation_response(result)

    async def _delete_saved_search(self, args: Dict) -> List[Dict]:
        await self.saved_search.delete_search(args["saved_search_id"], compartment_id=args.get("compartment_id"))
        return [{"type": "text", "text": _dumps({"deleted": args["saved_search_id"]}, indent=2)}]

    # ── Dashboard handlers ─────────────────────────────────────────────

    async def _create_dashboard(self, args: Dict) -> List[Dict]:
        result = await self.dashboard_service.create_dashboard(
            display_name=args["display_name"],
            tiles=args["tiles"],
            description=args.get("description"),
            compartment_id=args.get("compartment_id"),
        )
        return self._operation_response(result)

    async def _list_dashboards(self, args: Dict) -> List[Dict]:
        result = await self.dashboard_service.list_dashboards(
            compartment_id=args.get("compartment_id")
        )
        return [{"type": "text", "text": _dumps(result, indent=2)}]

    async def _add_dashboard_tile(self, args: Dict) -> List[Dict]:
        result = await self.dashboard_service.add_tile(
            dashboard_id=args["dashboard_id"],
            title=args["title"],
            query=args["query"],
            visualization_type=args["visualization_type"],
            width=args.get("width"),
            height=args.get("height"),
        )
        return self._operation_response(result)

    async def _delete_dashboard(self, args: Dict) -> List[Dict]:
        result = await self.dashboard_service.delete_dashboard(args["dashboard_id"])
        return self._operation_response(result)

    # ── Estimation + Budget handlers ───────────────────────────────────

    async def _explain_query(self, args: Dict) -> List[Dict]:
        if self.query_engine.estimator is None:
            return [{"is_error": True, "type": "text", "text": _dumps({
                "error": "Estimator is not configured for this server instance.",
            })}]
        est = await self.query_engine.estimator.estimate(
            query=args["query"],
            time_range=args.get("time_range"),
            time_start=args.get("time_start"),
            time_end=args.get("time_end"),
        )
        return [{"type": "text", "text": _dumps(est.to_dict(), indent=2)}]

    async def _get_session_budget(self, args: Dict) -> List[Dict]:
        tracker = self.query_engine.budget_tracker
        if tracker is None:
            return [{"type": "text", "text": _dumps({
                "enabled": False,
                "message": "Budget tracking is disabled on this server.",
            })}]
        used = tracker.snapshot().to_dict()
        remaining = tracker.remaining()
        limits = {
            "enabled": tracker.limits.enabled,
            "max_queries_per_session": tracker.limits.max_queries_per_session,
            "max_bytes_per_session": tracker.limits.max_bytes_per_session,
            "max_cost_usd_per_session": tracker.limits.max_cost_usd_per_session,
        }
        return [{"type": "text", "text": _dumps(
            {"used": used, "remaining": remaining, "limits": limits}, indent=2
        )}]

    # ── Notification handlers ──────────────────────────────────────────

    async def _send_to_slack(self, args: Dict) -> List[Dict]:
        query_result = None
        if query := args.get("query"):
            query_result = await self.query_engine.execute(
                query=query,
                time_range=args.get("time_range", "last_1_hour"),
            )
        result = await self.notification_service.send_to_slack(
            message=args.get("message"),
            query_result=query_result,
            format_type=args.get("format", "summary"),
        )
        return [{"type": "text", "text": _dumps(result, indent=2)}]

    async def _send_to_telegram(self, args: Dict) -> List[Dict]:
        query_result = None
        if query := args.get("query"):
            query_result = await self.query_engine.execute(
                query=query,
                time_range=args.get("time_range", "last_1_hour"),
            )
        result = await self.notification_service.send_to_telegram(
            message=args.get("message"),
            query_result=query_result,
            format_type=args.get("format", "summary"),
            chat_id=args.get("chat_id"),
        )
        return [{"type": "text", "text": _dumps(result, indent=2)}]

    async def _export_transcript(self, args: Dict) -> List[Dict]:
        if not self.audit_logger:
            return [{"is_error": True, "type": "text", "text": _dumps({
                "error": "Audit logger unavailable; transcript export disabled.",
            })}]
        sid = args.get("session_id", "current")
        if sid == "current":
            sid = self.audit_logger.session_id
        # Enforce session ownership: each audit entry records its owner in the
        # "user" field. Refuse export if any entry in the requested session
        # belongs to a different user, so no one can read another user's
        # transcript (including result-data previews) by guessing a session id.
        current_user = self.user_store.user_id
        owners = {
            entry.get("user")
            for entry in self.audit_logger.iter_entries(session_id=sid)
            if entry.get("user") is not None
        }
        if owners - {current_user}:
            return [{"is_error": True, "type": "text", "text": _dumps({
                "error": "Access denied: session belongs to a different user.",
            })}]
        out_dir = self.settings.transcript_dir
        try:
            result = self.audit_logger.export_transcript(
                session_id=sid,
                out_dir=out_dir,
                include_results=bool(args.get("include_results", True)),
                redact=bool(args.get("redact", False)),
            )
        except Exception as e:
            logger.exception("export_transcript failed")
            return [{"is_error": True, "type": "text", "text": _dumps({"error": str(e)})}]
        return [{"type": "text", "text": _dumps(result, indent=2)}]

    async def _record_investigation(self, args: Dict) -> List[Dict]:
        name = args.get("name")
        if not isinstance(name, str) or not name.strip():
            return [{"is_error": True, "type": "text", "text": _dumps({
                "status": "error",
                "error_code": "missing_name",
                "error": "name is required",
            }, indent=2)}]
        if self.playbook_recorder is None:
            return [{"is_error": True, "type": "text", "text": _dumps({
                "status": "error",
                "error_code": "audit_logger_unavailable",
                "error": "Audit logger unavailable; investigation recording disabled.",
            }, indent=2)}]

        try:
            result = self.playbook_recorder.record(
                name=name.strip(),
                description=args.get("description"),
                since=args.get("since"),
                until=args.get("until"),
            )
        except ValueError as e:
            return [{"is_error": True, "type": "text", "text": _dumps({
                "status": "error",
                "error_code": "invalid_time_window",
                "error": str(e),
            }, indent=2)}]
        return [{"type": "text", "text": _dumps(result, indent=2)}]

    async def _list_playbooks(self, args: Dict) -> List[Dict]:
        return [{"type": "text", "text": _dumps({
            "playbooks": self.playbook_store.list(),
        }, indent=2)}]

    async def _get_playbook(self, args: Dict) -> List[Dict]:
        playbook_id = args.get("playbook_id")
        if not isinstance(playbook_id, str) or not playbook_id.strip():
            return [{"is_error": True, "type": "text", "text": _dumps({
                "status": "error",
                "error_code": "missing_playbook_id",
                "error": "playbook_id is required",
            }, indent=2)}]

        normalized_id = playbook_id.strip()
        try:
            result = self.playbook_store.get(normalized_id)
        except PlaybookNotFoundError:
            return [{"is_error": True, "type": "text", "text": _dumps({
                "status": "error",
                "error_code": "playbook_not_found",
                "error": f"Playbook '{normalized_id}' was not found.",
            }, indent=2)}]
        return [{"type": "text", "text": _dumps(result, indent=2)}]

    async def _delete_playbook(self, args: Dict) -> List[Dict]:
        playbook_id = args.get("playbook_id")
        if not isinstance(playbook_id, str) or not playbook_id.strip():
            return [{"is_error": True, "type": "text", "text": _dumps({
                "status": "error",
                "error_code": "missing_playbook_id",
                "error": "playbook_id is required",
            }, indent=2)}]

        normalized_id = playbook_id.strip()
        deleted = self.playbook_store.delete(normalized_id)
        return [{"type": "text", "text": _dumps({
            "deleted": deleted,
            "playbook_id": normalized_id,
        }, indent=2)}]
