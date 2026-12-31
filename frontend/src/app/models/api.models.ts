export type LeadStatus =
  | 'Not Sent'
  | 'Sending'
  | 'Sent'
  | 'Replied'
  | 'Call Booked'
  | 'Won'
  | 'Skipped';

export type IdeaStage = 'exploring' | 'validating' | 'building' | 'dropped';
export type LeadGenStage =
  | 'researching'
  | 'domain_bought'
  | 'site_live'
  | 'gsc_submitted'
  | 'first_calls_free'
  | 'rented_monthly';

export interface HealthResponse {
  status: 'ok' | 'degraded';
  app_name: string;
  version: string;
  environment: string;
  mongo_connected: boolean;
  counts: Record<string, number>;
  error: string;
  scheduler?: Record<string, unknown>;
}

export interface Lead {
  lead_key: string;
  batch: string;
  segment: string;
  rank: number;
  name: string;
  location: string;
  category: string;
  channel: string;
  email: string;
  email_status: string;
  phone_or_social: string;
  website_or_link: string;
  problems: string[];
  message_ready: string;
  email_subject: string;
  email_body: string;
  offer_anchor: string;
  status: LeadStatus;
  send_date: string;
  day3_followup: string;
  day7_followup: string;
  reply_notes: string;
  next_step: string;
  phone_outreach_status?: string;
}

export interface PhoneOutreachResponse {
  lead_key: string;
  business: string;
  phone_number: string;
  status: 'sent';
  channels_sent: Array<'sms' | 'whatsapp'>;
  provider_message_ids: Record<string, string>;
}

export interface JobProposal {
  source: string;
  project_url: string;
  title: string;
  country: string;
  city: string;
  project_type: string;
  budget: string;
  proposal_count: string;
  posted_at: string;
  tier: string;
  score: number;
  reason: string;
  proposal_body: string;
  status: string;
}

export interface SourceCatalogStatus {
  source: string;
  url: string;
  mode: string;
  status: 'ok' | 'auth_required' | 'blocked' | 'manual_only' | 'error' | 'pending';
  eligible_count: number;
  note: string;
  error: string;
}

export interface UnifiedSearchResponse {
  catalog_total: number;
  proposals_saved: number;
  proposals_high: number;
  proposals_medium: number;
  proposals_skipped: number;
  manual_files_loaded: Record<string, number>;
  local_leads_discovered: number;
  total_leads_saved: number;
  templates_generated: number;
  emailable_ready_count: number;
  sources: SourceCatalogStatus[];
  agent_summary: Record<string, unknown>;
  leads: Lead[];
  proposals: JobProposal[];
  warnings: string[];
}

export interface SendBatchItem {
  lead_key: string;
  business: string;
  email: string;
  subject: string;
  word_count: number;
  action: 'dry_run' | 'sent' | 'skipped';
  reason: string;
  message_id: string;
}

export interface SendBatchResponse {
  batch: string;
  dry_run: boolean;
  sent_count: number;
  skipped_count: number;
  items: SendBatchItem[];
}

export interface SentMailResponse {
  summary: {
    total: number;
    replied: number;
    awaiting: number;
  };
  items: Array<{
    message_id: string;
    lead_key: string;
    batch: string;
    business: string;
    recipient: string;
    subject: string;
    sent_at: string;
    replied_at: string | null;
    reply_from: string;
    reply_subject: string;
    source: string;
  }>;
}

export interface IdeaDossier {
  idea_key: string;
  problem: string;
  category: string;
  target_audience: string;
  skills: string[];
  budget_usd: number;
  target_mrr_usd: number;
  step_1_problem_brief: Record<string, unknown>;
  step_2_trustmrr: {
    explore_url?: string;
    mode?: string;
    note?: string;
    verified_startups?: Array<Record<string, unknown>>;
  };
  step_3_flippa: {
    search_url?: string;
    projection_at_target_mrr?: {
      target_arr_usd?: number;
      estimated_sale_range_by_arr_usd?: number[];
      estimated_sale_range_by_profit_usd?: number[];
    };
  };
  step_4_ideabrowser: {
    database_url?: string;
    trends_url?: string;
    trend_checks?: string[];
  };
  step_5_validation: {
    checklist?: string[];
    next_action?: string;
  };
  status: IdeaStage;
  chosen_angle: string;
  validation_notes: string;
  created_at: string;
  updated_at: string;
}

export interface LocalLeadGenSite {
  site_key: string;
  service: string;
  recommended_domain: string;
  estimated_domain_cost_yearly_usd: number;
  estimated_twilio_monthly_usd: number;
  top_5_markets: Array<{
    city: string;
    state: string;
    service: string;
    monthly_searches_estimate: number;
    estimated_local_companies: number;
    competitor_data_source: string;
    searches_gt_companies: boolean;
    opportunity_ratio: number;
    exact_domain: string;
  }>;
  qa_pages: Array<{
    slug: string;
    question: string;
    first_line_answer: string;
    html_snippet: string;
  }>;
  twilio_phone_number: string;
  forward_to_phone: string;
  connector_disclosure: string;
  no_fake_gbp_listing: boolean;
  google_search_console_checklist: string[];
  google_search_console_submitted: boolean;
  domain_purchased: boolean;
  free_trial_calls_given: number;
  flat_monthly_fee_usd: number;
  months_to_10k_goal: number;
  projected_10_month_revenue_usd: number;
  partner_pitch_template: string;
  partner_company_name: string;
  partner_company_email: string;
  status: LeadGenStage;
  notes: string;
  created_at: string;
  updated_at: string;
}

export interface BarChartRow {
  label: string;
  total: number;
  sub?: number;
  max?: number;
  color: string;
  text: string;
}
