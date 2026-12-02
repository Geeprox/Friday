"""控制台 HTTP 契约名与 CLI 导出文件共用的模型清单。"""

from . import action_contracts as actions
from . import archive_contracts as archive
from . import arl_rule_planning as planning
from . import contracts, diagnostics
from . import core_rule_contracts as core
from . import geek_contracts as geek
from . import measurement_settings_contracts as measurements
from . import media_contracts as media
from . import query_contracts as query
from . import rule_contracts as rules
from . import rule_deployment as deployment
from . import rule_runtime as runtime
from . import rule_text as text
from .schema_export import write_schemas

API_MODELS = {
    "snapshot": contracts.Snapshot,
    "action_request": contracts.ActionRequest,
    "action_trace": contracts.ActionTrace,
    "light_plan_request": actions.LightPlanRequest,
    "light_execution_trace": actions.LightExecutionTrace,
    "device_plan_request": actions.DevicePlanRequest,
    "geek_session_status": geek.GeekSessionView,
    "geek_inventory": geek.GeekInventoryView,
    "media_probe_request": media.MediaProbeRequest,
    "media_probe_result": media.MediaProbeResult,
    "measurement_edit": measurements.EditMeasurement,
    "measurement_exclude": measurements.ExcludeMeasurement,
    "measurement_change": measurements.MeasurementChange,
    "measurement_settings": measurements.MeasurementSettingsView,
    "measurement_group": measurements.EditMeasurementGroup,
    "calibration_preview_request": measurements.PreviewRelativeCalibration,
    "calibration_preview": measurements.CalibrationPreview,
    "calibration_approval": measurements.ApproveRelativeCalibration,
    "rule_ir": rules.RuleIR,
    "rule_compilation": rules.RuleCompilation,
    "rule_deployment": deployment.RuleDeployment,
    "rule_run": runtime.RuleRun,
    "rule_text_request": text.RuleTextRequest,
    "rule_text_context": text.RuleTextContext,
    "rule_text_result": text.RuleTextResult,
    "core_rule_proposal": core.CoreRuleProposal,
    "core_rule_plan": core.CoreRulePlan,
    "core_rule_record": core.CoreRuleRecord,
    "core_rule_approval": core.CoreRuleApproval,
    "core_rule_run": core.CoreRuleRun,
    "rule_analysis_request": planning.RuleAnalysisRequest,
    "rule_analysis_context": planning.RuleAnalysisContext,
    "rule_analysis_review": planning.RuleAnalysisReview,
    "rule_analysis_approval": planning.RuleAnalysisApproval,
    "rule_analysis_result": planning.RuleAnalysisResult,
    "archive_time_range": archive.ArchiveTimeRange,
    "archive_camera_edit": archive.ArchiveCameraEdit,
    "archive_resolve_request": archive.ArchiveResolveRequest,
    "archive_segment_ref": archive.ArchiveSegmentRef,
    "archive_resolution": archive.ArchiveResolution,
    "archive_playback_request": archive.ArchivePlaybackRequest,
    "archive_playback_plan": archive.ArchivePlaybackPlan,
    "archive_playback_cancel": archive.ArchivePlaybackCancel,
}


def export_console_schemas(destination):
    aliases = {
        geek.BackgroundRequest: "GeekBackgroundRequest",
        geek.ConnectionIntent: "GeekConnectionIntent",
        geek.GeekSessionView: "GeekSessionStatus",
        geek.GeekInventoryView: "GeekInventory",
    }
    models = (
        *API_MODELS.values(), geek.BackgroundRequest, geek.ConnectionIntent,
        diagnostics.DiagnosticsExportRequest, diagnostics.DiagnosticsPolicy, diagnostics.DiagnosticsReport,
        contracts.PhysicalDevice, actions.LightAuthority, actions.HomeDeviceAuthority,
        rules.RuleEvaluation, rules.ModeLease, rules.RuleTrial, deployment.ManagedRuleRecord,
        deployment.RemoveRuleAction, deployment.RuleApproval, deployment.RulePlanRef,
        query.HomeQuery, query.HomeQueryResult,
    )
    write_schemas(destination, {aliases.get(model, model.__name__): model for model in models})
