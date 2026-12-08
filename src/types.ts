export type Page = "dashboard" | "inventory" | "deviceDetail" | "ticketDetail" | "createTicket" | "deploymentQueue" | "templates" | "templateRequests" | "developerConsole";
export type UserRole = "Network Engineer" | "Approver" | "Change Manager";
export type ComplianceStatus = "Compliant" | "Non-Compliant" | "Device Unreachable" | "Scan Pending";
export type ReachabilityFilter = "reachable" | "unreachable";
export type TicketStatus = "Pending Approval" | "Approved" | "Queued" | "In Progress" | "Complete" | "Partially Complete" | "Skipped" | "Failed" | "Rejected" | "Cancelled" | "Rollback Completed" | "Rollback Failed";
export type TemplateApprovalStatus = "Pending Approval" | "Approved" | "Rejected";

export type Finding = {
  id: string;
  templateKey: string;
  policyVariantId?: string;
  title: string;
  standard: string;
  description?: string;
  reason: string;
  currentValue: string;
  expectedValue: string;
  detectedAt: string;
  latestScanStatus?: "Still Detected" | "No Longer Detected" | "Device Not In Latest Scan";
  latestScanNote?: string;
  rollbackPlan?: {
    available: boolean;
    policyId: string;
    title: string;
    summary: string;
    commands: string[];
    sourceConfig: string;
  } | null;
  executionStatus?: "Pending Execution" | "Executed" | "Skipped" | "Reversion Required" | string;
  executionReason?: string;
  implementationAttempted?: boolean;
  rollbackCapturedAt?: string;
  runtimeRollbackPlan?: {
    available: boolean;
    policyId: string;
    title: string;
    summary: string;
    commands: string[];
    sourceConfig: string;
  } | null;
  policyRollback?: {
    available: boolean;
    status: "Available" | "Unavailable" | "Queued" | "Completed" | "Failed" | string;
    reason: string;
    queueId?: string;
  };
  activeTicket?: {
    ticketId: string;
    plannedStart: string;
    status: string;
  } | null;
};

export type Device = {
  id: string;
  hostname: string;
  role: string;
  hardwareType: string;
  managementIp: string;
  configSnapshotPath?: string;
  configSnapshotFilename?: string;
  site: string;
  lastScanned: string;
  complianceStatus: ComplianceStatus;
  findings: Finding[];
};

export type RemediationTemplate = {
  hardwareTypes: string[];
  key: string;
  policySettingId?: string;
  findingName: string;
  agreedSetting: string;
  standard: string;
  implementationCommands: string[];
  prePostCheckCommands?: string[];
  failureBehaviour: string;
  approvalStatus: TemplateApprovalStatus;
  updatedAt: string;
};

export type PolicySetting = {
  id: string;
  settingNumber: string;
  title: string;
  settingPayload: string;
  standard: string;
  description: string;
  createdAt: string;
  updatedAt?: string;
  updatedBy?: string;
  variantNumber?: number;
  supersedesPolicyId?: string;
  confirmNewVariant?: boolean;
  proposedTemplate?: {
    findingName: string;
    hardwareTypes: string[];
    implementationCommands: string[];
    prePostCheckCommands: string[];
    submitterComment: string;
  };
};

export type PolicyLookupResult = {
  settingNumber: string;
  exists: boolean;
  currentPolicy?: PolicySetting | null;
  variants: PolicySetting[];
  templates: RemediationTemplate[];
  nextVariant: number;
};

export type TemplateRequest = {
  id: string;
  templateKey: string;
  findingName: string;
  hardwareType: string;
  policySettingTitle: string;
  requestor: string;
  submitterComment: string;
  status: TemplateApprovalStatus;
  submittedAt: string;
  reviewer?: string;
  reviewNote?: string;
};

export type TicketDevice = {
  deviceId: string;
  hostname: string;
  role: string;
  hardwareType: string;
  managementIp: string;
  configSnapshotPath?: string;
  configSnapshotFilename?: string;
  findings: Finding[];
  deploymentRun?: DeploymentRunResult;
};

export type PolicyRollbackTarget = {
  deviceId: string;
  hostname: string;
  policyId: string;
};

export type FindingExecutionStatus = "Executed Successfully" | "Skipped" | "Validation Failed";

export type FindingExecutionResult = {
  findingId: string;
  status: FindingExecutionStatus;
  message?: string;
};

export type DeploymentRunResult = {
  runId: string;
  status: "Successful" | "Failed" | "Not Started";
  failureStage?: "Validation" | "Implementation";
  failureReason?: string;
  implementationCommands: Array<{ command: string; status: "Executed" | "Skipped" }>;
  findingResults?: FindingExecutionResult[];
};

export type Ticket = {
  id: string;
  crNumber: string;
  requestor: string;
  requestorRole: UserRole;
  devices: TicketDevice[];
  plannedStart: string;
  plannedEnd: string;
  status: TicketStatus;
  implementationPlan: string;
  backoutPlan: string;
  createdAt: string;
  deploymentRun?: DeploymentRunResult;
  rollback?: {
    available: boolean;
    reason: string;
    executedAt?: string;
    expiresAt?: string;
    commandCount: number;
    queueId?: string;
  };
};

export type DeploymentQueueItem = {
  queueId: string;
  ticketId: string;
  status: "Queued" | "Processing" | "Complete" | "Skipped" | "Failed" | string;
  priority: number;
  queuedBy?: string;
  deviceCount?: number;
  policyCount?: number;
  queuedAt: string;
  availableAt: string;
  lockedAt?: string;
  lockedBy?: string;
  startedAt?: string;
  completedAt?: string;
  nextExecutionAt?: string;
  attemptCount: number;
  lastError?: string;
  ticket?: Ticket;
  executionPlan?: DeploymentExecutionPlan;
  result?: unknown;
  executorResponse?: {
    ticketId: string;
    capturedAt: string;
    crNumber: string;
    requestPayload: unknown;
    response: unknown;
  } | null;
};

export type DeploymentWorkerHealth = {
  workerId: string;
  status: string;
  lastSeenAt: string;
  detail?: string;
  processedCount?: number;
  lastQueueId?: string;
};

export type AdHocExecutorResult = {
  ticketId: string;
  queueId: string;
  status: string;
  crNumber: string;
  executedBy: string;
  simulated: boolean;
  requestPayload: {
    id: string;
    cr_number: string;
    device: string;
    workflow_tasks: Array<{
      command: string[];
      type: string;
      description: string;
    }>;
  };
  ticket: Ticket;
  queueItem: DeploymentQueueItem;
};

export type AdHocExecutionStatus = {
  ticketId: string;
  queueId: string;
  status: string;
  queueItem: DeploymentQueueItem;
  result?: {
    ticketId: string;
    capturedAt: string;
    crNumber: string;
    requestPayload: unknown;
    response: unknown;
  } | null;
};

export type DeploymentExecutionPlan = {
  ticketId?: string;
  devices: Array<{
    hostname?: string;
    managementIp?: string;
    hardwareType?: string;
    findings: Array<{
      policyId: string;
      title?: string;
      status: "Pending Execution" | "Skipped" | string;
      reason?: string;
      implementationCommands?: string[];
      implementationAttempted?: boolean;
      rollbackCapturedAt?: string;
      runtimeRollbackPlan?: {
        available: boolean;
        policyId: string;
        title: string;
        summary: string;
        commands: string[];
        sourceConfig: string;
      } | null;
    }>;
  }>;
};


export const roleOptions: UserRole[] = ["Network Engineer", "Approver", "Change Manager"];
export const ticketStatusOptions: TicketStatus[] = ["Pending Approval", "Approved", "Queued", "In Progress", "Complete", "Partially Complete", "Skipped", "Failed", "Rejected", "Cancelled"];
export const pageValues: Page[] = ["dashboard", "inventory", "deviceDetail", "ticketDetail", "createTicket", "deploymentQueue", "templates", "templateRequests", "developerConsole"];





