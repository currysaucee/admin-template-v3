import React, { useState } from "react";
import { Button } from "primereact/button";
import { Tag } from "primereact/tag";
import { Card } from "primereact/card";
import { Dialog } from "primereact/dialog";
import { InputText } from "primereact/inputtext";

import type { DeploymentRunResult, Finding, FindingExecutionResult, PolicySetting, RemediationTemplate, TicketDevice } from "./types";
import { findPolicySettingForFinding, formatConfigText, formatDateTime, getFindingDisplayTitle, getTemplateDisplayName, resolveTemplateForDevice } from "./helpers";
import { navigateToPortalPath, portalRoutePaths, setRouteValue } from "./portalRouteState";

function openTicket(ticketId: string) {
  setRouteValue("netcomply:selectedTicketId", ticketId);
  navigateToPortalPath(portalRoutePaths.ticketDetail, { ticketId });
}

function ActiveTicketWarning({ finding }: { finding: Finding }) {
  if (!finding.activeTicket) return null;
  const schedule = finding.activeTicket.plannedStart ? ` for ${formatDateTime(finding.activeTicket.plannedStart)}` : "";
  return (
    <div className="finding-scheduled-warning">
      <i className="pi pi-clock" />
      <div>
        <strong>Already scheduled{schedule}</strong>
        <p>This device and policy cannot be selected again while the existing request is active. <button type="button" onClick={() => openTicket(finding.activeTicket!.ticketId)}>{finding.activeTicket.ticketId}</button></p>
      </div>
    </div>
  );
}

function RuntimeRollbackPanel({ finding, onRollback }: { finding: Finding; onRollback?: () => void }) {
  const commands = finding.runtimeRollbackPlan?.commands ?? [];
  if (commands.length === 0) return <div className="finding-runtime-rollback unavailable"><div className="finding-runtime-rollback-header"><div><strong>Live Rollback Commands</strong><span>No runtime rollback commands were captured.</span></div></div></div>;
  return (
    <div className="finding-runtime-rollback">
      <div className="finding-runtime-rollback-header"><div><strong>Live Rollback Commands</strong><span>{finding.runtimeRollbackPlan?.summary || "Captured immediately before implementation."}</span></div>{finding.policyRollback && <Tag value={finding.policyRollback.status} severity={finding.policyRollback.status === "Completed" ? "success" : finding.policyRollback.status === "Failed" ? "danger" : finding.policyRollback.available ? "info" : "secondary"} rounded />}</div>
      <div className="command-list compact-command-list">{commands.map((command, index) => <div key={`${command}-${index}`} className="command-line"><span>{index + 1}</span><code>{formatConfigText(command)}</code></div>)}</div>
      <div className="finding-runtime-rollback-footer"><span>{finding.policyRollback?.reason || "This evidence remains attached to the request."}</span>{finding.policyRollback?.available && onRollback && <Button label="Revert This Policy" icon="pi pi-history" severity="warning" outlined size="small" onClick={onRollback} />}</div>
    </div>
  );
}

function RemediationJourney({ finding, agreedSetting, template, run, implementationOnly, policySetting, showPolicyModel, showFailureBehaviour, rollbackAction }: { finding: Finding; agreedSetting: string; template?: RemediationTemplate; run?: DeploymentRunResult; implementationOnly: boolean; policySetting?: PolicySetting; showPolicyModel?: boolean; showFailureBehaviour?: boolean; rollbackAction?: () => void }) {
  return (
    <div className="remediation-journey">
      <section className="remediation-lane current-state-lane">
        <div className="setting-evidence current"><strong>Current Setting</strong><pre>{formatConfigText(finding.currentValue || finding.reason) || "Current setting was not included in the scan payload."}</pre></div>
        {finding.executionStatus && <RuntimeRollbackPanel finding={finding} onRollback={rollbackAction} />}
      </section>
      <section className="remediation-lane target-state-lane">
        <div className="setting-evidence agreed"><strong>Agreed Setting</strong><pre>{formatConfigText(agreedSetting) || "No agreed setting is configured."}</pre></div>
        <TemplateExecutionPreview template={template} run={run} mode={implementationOnly ? "implementation" : "full"} policySetting={policySetting} showPolicyModel={showPolicyModel} showFailureBehaviour={showFailureBehaviour} />
      </section>
    </div>
  );
}

export function FindingDetailCard({ finding, template, run, executionResult, defaultExpanded = false, implementationOnly = false, policySetting, showPolicyModel = false, skipRemediationReason, onRollback }: { finding: Finding; template?: RemediationTemplate; run?: DeploymentRunResult; executionResult?: FindingExecutionResult; defaultExpanded?: boolean; implementationOnly?: boolean; policySetting?: PolicySetting; policySupported?: boolean; showPolicyModel?: boolean; skipRemediationReason?: string; onRollback?: (finding: Finding, crTicket: string) => Promise<void> | void }) {
  const [expanded, setExpanded] = useState(defaultExpanded);
  const [showRollbackDialog, setShowRollbackDialog] = useState(false);
  const [rollbackCrTicket, setRollbackCrTicket] = useState("");
  const [rollbackSubmitting, setRollbackSubmitting] = useState(false);
  const [rollbackError, setRollbackError] = useState("");
  const executionStatus = executionResult ? displayExecutionStatus(executionResult.status) : "";
  const executionFailed = executionStatus === "Validation Failed";
  const recordedStatus = finding.executionStatus || "";
  const isSkippedByLatestScan = !recordedStatus && Boolean(skipRemediationReason);
  const displayedStatus = finding.policyRollback?.status === "Completed" ? "Reverted" : recordedStatus;
  const displayTitle = getFindingDisplayTitle(finding, policySetting ? [policySetting] : []);
  const agreedSetting = policySetting?.settingPayload || finding.expectedValue || template?.agreedSetting || "";
  const confirmRollback = async () => {
    const value = rollbackCrTicket.trim();
    if (!value || !onRollback) return;
    setRollbackSubmitting(true);
    setRollbackError("");
    try {
      await onRollback(finding, value);
      setShowRollbackDialog(false);
      setRollbackCrTicket("");
    } catch (error) {
      setRollbackError(error instanceof Error ? error.message : "Unable to queue this policy rollback.");
    } finally {
      setRollbackSubmitting(false);
    }
  };
  return (
    <Card className="finding-detail-card">
      <div className="finding-detail-header">
        <div><div className="finding-title-row"><Tag className="policy-id-tag" value={finding.id} severity="info" rounded /><h3>{displayTitle}</h3></div><p>{formatDateTime(finding.detectedAt)}</p></div>
        <div className="action-row">{displayedStatus && <Tag value={displayedStatus} severity={displayedStatus === "Executed" || displayedStatus === "Reverted" ? "success" : displayedStatus === "Reversion Required" ? "danger" : "warning"} rounded />}{isSkippedByLatestScan && <Tag value="Skipped by latest scan" severity="warning" rounded />}{!displayedStatus && !isSkippedByLatestScan && executionResult && <Tag value={executionStatus} severity={executionStatus === "Executed Successfully" ? "success" : executionFailed ? "danger" : "secondary"} rounded />}{!displayedStatus && !isSkippedByLatestScan && !executionResult && run && <Tag value={run.status} severity={run.status === "Successful" ? "success" : "danger"} rounded />}<Button label={expanded ? "Collapse" : "Expand"} icon={expanded ? "pi pi-chevron-up" : "pi pi-chevron-down"} size="small" outlined onClick={() => setExpanded((prev) => !prev)} /></div>
      </div>
      <ActiveTicketWarning finding={finding} />
      {expanded && <>
      {isSkippedByLatestScan && <div className="latest-scan-skip-box"><i className="pi pi-info-circle" /><div><strong>Execution will skip this finding</strong><p>{skipRemediationReason}</p></div></div>}
      <RemediationJourney finding={finding} agreedSetting={agreedSetting} template={template} run={run} implementationOnly={implementationOnly} policySetting={policySetting} showPolicyModel={showPolicyModel} rollbackAction={onRollback ? () => setShowRollbackDialog(true) : undefined} />
      </>}
      <Dialog visible={showRollbackDialog} onHide={() => { if (!rollbackSubmitting) setShowRollbackDialog(false); }} header={`Revert ${finding.id}`} style={{ width: "min(30rem, calc(100vw - 2rem))" }} modal footer={<div className="release-dialog-footer"><Button label="Cancel" outlined disabled={rollbackSubmitting} onClick={() => setShowRollbackDialog(false)} /><Button label="Confirm Revert" icon="pi pi-history" severity="warning" loading={rollbackSubmitting} disabled={!rollbackCrTicket.trim()} onClick={() => void confirmRollback()} /></div>}>
        <div className="release-dialog-body"><p>Only this policy on this device will be reverted using the live commands shown above.</p><label htmlFor={`policy-rollback-cr-${finding.id}`}>Rollback CR Number</label><InputText id={`policy-rollback-cr-${finding.id}`} value={rollbackCrTicket} onChange={(event) => setRollbackCrTicket(event.target.value)} placeholder="e.g. CR12345678" autoFocus />{rollbackError && <small className="p-error">{rollbackError}</small>}</div>
      </Dialog>
    </Card>
  );
}

function displayExecutionStatus(status: FindingExecutionResult["status"]) {
  return status;
}

function displayFailureStage(stage?: string) {
  if (!stage) return "Deployment";
  return stage;
}

export function DeviceFixGroup({ device, templates, policySettings = [], defaultExpanded = false, showFailureBehaviour = false, showPolicyModel = false, implementationOnly = false }: { device: TicketDevice; templates: RemediationTemplate[]; policySettings?: PolicySetting[]; defaultExpanded?: boolean; showFailureBehaviour?: boolean; showPolicyModel?: boolean; implementationOnly?: boolean }) {
  const [expanded, setExpanded] = useState(defaultExpanded);
  return (
    <div className="nested-card collapsible-device-card">
      <button className="collapsible-header device-collapse-header" type="button" onClick={() => setExpanded((prev) => !prev)} aria-expanded={expanded}>
        <div>
          <h3>{device.hostname}</h3>
          <p>{device.role} • {device.hardwareType} • {device.managementIp}</p>
        </div>
        <div className="collapse-meta">
          <i className={expanded ? "pi pi-chevron-up" : "pi pi-chevron-down"} />
        </div>
      </button>
      {expanded && (
        <div className="device-fix-stack">
          {device.findings.map((finding, index) => {
            const template = resolveTemplateForDevice(device, finding, templates, policySettings);
            const policySetting = template?.policySettingId ? policySettings.find((setting) => setting.id === template.policySettingId) : findPolicySettingForFinding(finding, policySettings);
            return <FindingFixAccordion key={finding.id} finding={finding} template={template} policySetting={policySetting} defaultExpanded={index === 0} showFailureBehaviour={showFailureBehaviour} showPolicyModel={showPolicyModel} implementationOnly={implementationOnly} />;
          })}
        </div>
      )}
    </div>
  );
}

function FindingFixAccordion({ finding, template, policySetting, defaultExpanded = false, showFailureBehaviour = false, showPolicyModel = false, implementationOnly = false }: { finding: Finding; template?: RemediationTemplate; policySetting?: PolicySetting; defaultExpanded?: boolean; showFailureBehaviour?: boolean; showPolicyModel?: boolean; implementationOnly?: boolean }) {
  const [expanded, setExpanded] = useState(defaultExpanded);
  const displayTitle = getFindingDisplayTitle(finding, policySetting ? [policySetting] : []);
  const agreedSetting = policySetting?.settingPayload || finding.expectedValue || template?.agreedSetting || "";
  return (
    <div className="command-block">
      <button className="collapsible-header command-header" type="button" onClick={() => setExpanded((prev) => !prev)} aria-expanded={expanded}>
        <div>
          <div className="finding-title-row"><Tag className="policy-id-tag" value={finding.id} severity="info" rounded /><strong>{displayTitle}</strong></div>
          <span>{template ? `${getTemplateDisplayName(template)} - updated ${formatDateTime(template.updatedAt)}` : "No template configured yet"}</span>
        </div>
        <div className="collapse-meta">
          <i className={expanded ? "pi pi-chevron-up" : "pi pi-chevron-down"} />
        </div>
      </button>
      {expanded && <>
        <ActiveTicketWarning finding={finding} />
        <RemediationJourney finding={finding} agreedSetting={agreedSetting} template={template} implementationOnly={implementationOnly} policySetting={policySetting} showPolicyModel={showPolicyModel} showFailureBehaviour={showFailureBehaviour} />
      </>}
    </div>
  );
}

export function TemplateExecutionPreview({ template, run, showFailureBehaviour = false, mode = "full", policySetting, showPolicyModel = false }: { template?: RemediationTemplate; run?: DeploymentRunResult; showFailureBehaviour?: boolean; mode?: "full" | "implementation"; policySetting?: PolicySetting; showPolicyModel?: boolean }) {
  if (!template) return <div className="empty-pre"><strong>No approved fix template configured.</strong><span>Please contact the hardware SME to upload and approve a fix template in the portal before this finding can be remediated.</span></div>;
  return (
    <div className="execution-preview">
      {run && <div className="run-alert-inline"><strong>{run.status === "Successful" ? "Deployment completed" : `${displayFailureStage(run.failureStage)} failed`}</strong><p>{run.failureReason ?? `${run.runId} completed and evidence is shown against each command below.`}</p></div>}
      {showPolicyModel && <PolicyModelBlock setting={policySetting} fallbackPayload={template.agreedSetting} />}
      <CommandList phase="fix" title="Implementation Commands" badge={run ? (run.implementationCommands.some((item) => item.status === "Executed") ? "Executed" : "Skipped") : undefined} commands={template.implementationCommands} runCommands={run?.implementationCommands} />
      {showFailureBehaviour && <div className="failure-behaviour-box"><strong>Failure behaviour</strong><p>{template.failureBehaviour}</p></div>}
    </div>
  );
}

function PolicyModelBlock({ setting, fallbackPayload }: { setting?: PolicySetting; fallbackPayload: string }) {
  return (
    <div className="policy-model-block">
      <div>
        <span>Policy Setting model</span>
        <strong>{setting?.title ?? "Template-linked policy payload"}</strong>
      </div>
      <pre>{formatConfigText(setting?.settingPayload || fallbackPayload) || "No Policy Setting payload linked."}</pre>
    </div>
  );
}

function CommandList({ phase = "fix", title, badge, commands, runCommands }: { phase?: "fix"; title: string; badge?: string; commands: string[]; runCommands?: DeploymentRunResult["implementationCommands"] }) {
  return (
    <div className={`execution-section phase-section phase-${phase}`}>
      <div className="execution-section-header"><strong>{title}</strong>{badge && <Tag value={badge} severity="warning" />}</div>
      <div className="command-list">{commands.map((command, index) => {
        const runCommand = runCommands?.[index];
        return <div key={`${command}-${index}`} className="command-line"><span>{index + 1}</span><code>{formatConfigText(command)}</code>{runCommand && <Tag value={runCommand.status} severity={runCommand.status === "Executed" ? "success" : "secondary"} />}</div>;
      })}</div>
    </div>
  );
}





