export type Api = (
  path: string,
  body?: unknown,
  method?: string,
  responseType?: "json" | "blob",
) => Promise<any>;
export type Session = {
  id: string;
  title: string;
  summary: string;
  messages?: { role: string; content: string }[];
};
export type ReviewBrief = {
  revision: number; background: string; description: string; hash: string; created_at: number;
  origin?: string;
  criteria: {id: string; description: string; goal?: string}[];
};
export type CompletionReview = {
  id: string; version: string; verdict: string; summary: string; created_at: number;
  checks: {criterion_id: string; verdict: string; reason: string; evidence_refs: string[]}[];
};
export type Run = {
  id: string;
  revision: number;
  state_version: number;
  plan_hash?: string;
  code_permission?: {approved:boolean;revision:number;plan_hash:string;actor?:string;at?:number} | null;
  archived?: boolean;
  requires_reconciliation?: boolean;
  sandbox_attention?: string;
  question: string;
  review_brief?: ReviewBrief;
  completion_review?: CompletionReview;
  manual_review_request?: {id:string;status:string;created_at:number;updated_at:number};
  status: string;
  created_at: number;
  progress?: { completed: number; total: number };
  plan: {
    title: string;
    steps: {
      id: string;
      agent: string;
      goal: string;
      tool: string;
      arguments: Record<string, unknown>;
      bindings: Record<string, unknown>;
      depends_on: string[];
      success_criteria: string;
    }[];
    clarification?: string;
  };
  steps?: Record<
    string,
    {
      status: string;
      error?: string;
      result?: {
        summary: string;
        artifact_ref?: {id:string;version:number;checksum:string};
        agent_summary?: string;
        completion_review?: CompletionReview;
        data?: any;
        evidence?: any[];
      };
    }
  >;
  final_delivery?: {
    answer: string;
    limitations: string[];
    source_steps: string[];
  };
  usage: Record<string, number>;
  pending_approval?: unknown;
  events?: any[];
};
export type Preferences = {
  market: string;
  brand_style: string;
  forbidden_claims: string;
  notes: string;
  revision: number;
};
