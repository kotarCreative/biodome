export interface GcOptions {
  cutoffMs: number;
  apply: boolean;
  stateDir?: string;
  signal?: AbortSignal;
}

export interface GcItem {
  kind: "image" | "volume" | "microvm";
  id: string;
  tag?: string;
  timestampMs: number;
  bytes?: number;
  removed: boolean;
}

export interface GcResult {
  items: GcItem[];
  warnings: string[];
  errors: string[];
}
