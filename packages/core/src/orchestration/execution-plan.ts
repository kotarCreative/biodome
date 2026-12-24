/**
 * Provider-neutral description of an agent execution.  This is deliberately
 * free of Docker, ECS, filesystem-layout, and generated-script details: a
 * provider compiles this intent into its own deployment representation.
 */
import { Schema } from "effect";
import type { Capability } from "../core/capabilities.js";

export const EXECUTION_PLAN_VERSION = 2;

export type RequirementLevel = "required" | "preferred";

export interface CapabilityRequirement {
  capability: Capability;
  level: RequirementLevel;
  reason?: string;
}

export interface ResourceRequirements {
  cpu?: number;
  memoryMiB?: number;
  diskMiB?: number;
}

export interface IngressRule {
  /** Guest port the service listens on. */
  port: number;
  /** Optional stable host port; otherwise the runtime allocates one. */
  hostPort?: number;
  /** Host interface to bind; defaults to loopback. */
  bind?: string;
  /** Block start until the guest port accepts connections. */
  wait?: boolean;
}

export interface NetworkRequirement {
  /** Outbound allowlist. Empty means no egress; ["*"] means all public. */
  egress: string[];
  /** Host-to-guest TCP forwards. Empty means no ingress. */
  ingress: IngressRule[];
}

export type SecretExposure = "request-proxy" | "environment" | "file" | "agent-forwarding";

export type ArtifactTransport = "local" | "s3" | "gcs" | "azure" | "webdav" | (string & {});

export interface SecretRequirement {
  name: string;
  purpose: string;
  exposure: SecretExposure;
  destinations: string[];
  required: boolean;
}

export interface WorkspaceRequirement {
  strategy: "bind" | "clone" | "upload" | "snapshot";
  repository?: string;
  ref?: string;
  path?: string;
}

export interface ArtifactRequirement {
  path: string;
  required: boolean;
  /** How the artifact is delivered back to the host. */
  transport?: ArtifactTransport;
}

export interface ServiceRequirement {
  name: string;
  kind: string;
  version?: string;
  resources?: ResourceRequirements;
}

export interface ProcessRequirement {
  name: string;
  command: string[];
  mode: "daemon" | "oneshot";
  workingDirectory?: string;
}

export interface ActionRequirement {
  name: string;
  command: string[];
  intent: string;
  input: Record<string, unknown>;
  result?: string;
  timeout: string;
  cleanup: "always" | "on-success" | "never";
  requiredServices: string[];
  requiredProcesses: string[];
  capabilities: CapabilityRequirement[];
  resources?: ResourceRequirements;
  network: NetworkRequirement;
  secrets: SecretRequirement[];
  workspace: WorkspaceRequirement;
  artifacts: ArtifactRequirement[];
  validationCommands: string[][];
}

/** The portable contract passed to a provider before it renders resources. */
export interface ExecutionPlan {
  version: typeof EXECUTION_PLAN_VERSION;
  project: string;
  profile?: { name: string; fingerprint: string };
  target: { name: string; provider: string; options: Record<string, unknown> };
  task: ActionRequirement;
  services: ServiceRequirement[];
  processes: ProcessRequirement[];
}

const RequirementLevelSchema = Schema.Literals(["required", "preferred"]);
const ResourceRequirementsSchema = Schema.Struct({
  cpu: Schema.optional(Schema.Number.check(Schema.isGreaterThan(0))),
  memoryMiB: Schema.optional(Schema.Number.check(Schema.isGreaterThan(0))),
  diskMiB: Schema.optional(Schema.Number.check(Schema.isGreaterThan(0))),
});
const IngressRuleSchema = Schema.Struct({
  port: Schema.Number.check(
    Schema.isInt(),
    Schema.isGreaterThan(0),
    Schema.isLessThanOrEqualTo(65535),
  ),
  hostPort: Schema.optional(
    Schema.Number.check(Schema.isInt(), Schema.isGreaterThan(0), Schema.isLessThanOrEqualTo(65535)),
  ),
  bind: Schema.optional(Schema.String.check(Schema.isMinLength(1))),
  wait: Schema.optional(Schema.Boolean),
});
const NetworkRequirementSchema = Schema.Struct({
  egress: Schema.Array(Schema.String),
  ingress: Schema.Array(IngressRuleSchema),
});
const SecretRequirementSchema = Schema.Struct({
  name: Schema.String.check(Schema.isMinLength(1)),
  purpose: Schema.String.check(Schema.isMinLength(1)),
  exposure: Schema.Literals(["request-proxy", "environment", "file", "agent-forwarding"]),
  destinations: Schema.Array(Schema.String),
  required: Schema.Boolean,
});
const WorkspaceRequirementSchema = Schema.Struct({
  strategy: Schema.Literals(["bind", "clone", "upload", "snapshot"]),
  repository: Schema.optional(Schema.String),
  ref: Schema.optional(Schema.String),
  path: Schema.optional(Schema.String),
});
const ArtifactRequirementSchema = Schema.Struct({
  path: Schema.String.check(Schema.isMinLength(1)),
  required: Schema.Boolean,
  transport: Schema.optional(Schema.Literals(["local", "s3", "gcs", "azure", "webdav"])),
});
const CapabilityRequirementSchema = Schema.Struct({
  capability: Schema.String,
  level: RequirementLevelSchema,
  reason: Schema.optional(Schema.String),
});
const ServiceRequirementSchema = Schema.Struct({
  name: Schema.String.check(Schema.isMinLength(1)),
  kind: Schema.String.check(Schema.isMinLength(1)),
  version: Schema.optional(Schema.String),
  resources: Schema.optional(ResourceRequirementsSchema),
});
const ProcessRequirementSchema = Schema.Struct({
  name: Schema.String.check(Schema.isMinLength(1)),
  command: Schema.Array(Schema.String).check(Schema.isMinLength(1)),
  mode: Schema.Literals(["daemon", "oneshot"]),
  workingDirectory: Schema.optional(Schema.String),
});
const ActionRequirementSchema = Schema.Struct({
  name: Schema.String.check(Schema.isMinLength(1)),
  command: Schema.Array(Schema.String).check(Schema.isMinLength(1)),
  intent: Schema.String.check(Schema.isMinLength(1)),
  input: Schema.Record(Schema.String, Schema.Unknown),
  result: Schema.optional(Schema.String.check(Schema.isMinLength(1))),
  timeout: Schema.String.check(Schema.isMinLength(1)),
  cleanup: Schema.Literals(["always", "on-success", "never"]),
  requiredServices: Schema.Array(Schema.String),
  requiredProcesses: Schema.Array(Schema.String),
  capabilities: Schema.Array(CapabilityRequirementSchema),
  resources: Schema.optional(ResourceRequirementsSchema),
  network: NetworkRequirementSchema,
  secrets: Schema.Array(SecretRequirementSchema),
  workspace: WorkspaceRequirementSchema,
  artifacts: Schema.Array(ArtifactRequirementSchema),
  validationCommands: Schema.Array(Schema.Array(Schema.String)),
});

export const ExecutionPlanSchema = Schema.Struct({
  version: Schema.Literal(EXECUTION_PLAN_VERSION),
  project: Schema.String.check(Schema.isMinLength(1)),
  profile: Schema.optional(Schema.Struct({ name: Schema.String, fingerprint: Schema.String })),
  target: Schema.Struct({
    name: Schema.String.check(Schema.isMinLength(1)),
    provider: Schema.String.check(Schema.isMinLength(1)),
    options: Schema.Record(Schema.String, Schema.Unknown),
  }),
  task: ActionRequirementSchema,
  services: Schema.Array(ServiceRequirementSchema),
  processes: Schema.Array(ProcessRequirementSchema),
});

/** Decode an untrusted plan document and enforce its portable contract. */
export function decodeExecutionPlan(input: unknown): ExecutionPlan {
  return Schema.decodeUnknownSync(ExecutionPlanSchema)(input) as ExecutionPlan;
}
