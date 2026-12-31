import { HttpClient, HttpHeaders, HttpParams } from '@angular/common/http';
import { inject, Injectable } from '@angular/core';
import { Observable } from 'rxjs';
import {
  HealthResponse,
  IdeaDossier,
  IdeaStage,
  JobProposal,
  Lead,
  LeadGenStage,
  LeadStatus,
  LocalLeadGenSite,
  PhoneOutreachResponse,
  SendBatchResponse,
  SentMailResponse,
  UnifiedSearchResponse,
} from '../models/api.models';

@Injectable({ providedIn: 'root' })
export class OutreachApiService {
  private readonly http = inject(HttpClient);

  isSafeHttpUrl(url: string | null | undefined): boolean {
    if (typeof url !== 'string') {
      return false;
    }
    const cleaned = url.trim();
    if (!cleaned || cleaned.includes('\r') || cleaned.includes('\n')) {
      return false;
    }
    try {
      const parsed = new URL(cleaned);
      return (parsed.protocol === 'http:' || parsed.protocol === 'https:') && Boolean(parsed.host);
    } catch {
      return false;
    }
  }

  getHealth(): Observable<HealthResponse> {
    return this.http.get<HealthResponse>('/health');
  }

  getLeads(limit = 300): Observable<Lead[]> {
    const params = new HttpParams().set('limit', String(limit));
    return this.http.get<Lead[]>('/api/leads', { params });
  }

  updateLeadStatus(leadKey: string, status: LeadStatus): Observable<Lead> {
    const safeKey = encodeURIComponent(leadKey);
    return this.http.patch<Lead>(`/api/leads/${safeKey}/status`, { status });
  }

  updateLeadTemplate(
    leadKey: string,
    payload: { email?: string; email_subject: string; email_body: string },
  ): Observable<Lead> {
    const safeKey = encodeURIComponent(leadKey);
    return this.http.patch<Lead>(`/api/leads/${safeKey}/template`, payload);
  }

  runUnifiedSearch(): Observable<UnifiedSearchResponse> {
    return this.http.get<UnifiedSearchResponse>('/api/search');
  }

  sendSearchLeads(payload: {
    lead_key?: string;
    batch?: string;
    limit?: number;
    approved: boolean;
  }): Observable<SendBatchResponse> {
    return this.http.post<SendBatchResponse>('/api/search/send', payload);
  }

  sendOutreachBatch(payload: {
    batch: string;
    limit: number;
    dry_run: boolean;
    approved: boolean;
  }): Observable<SendBatchResponse> {
    return this.http.post<SendBatchResponse>('/api/outreach/send', payload);
  }

  sendApprovedPhoneOutreach(
    payload: {
      lead_key: string;
      message: string;
      approved: true;
      recipient_opted_in: true;
    },
    outreachKey: string,
  ): Observable<PhoneOutreachResponse> {
    const headers = new HttpHeaders().set('X-Outreach-Key', outreachKey);
    return this.http.post<PhoneOutreachResponse>('/api/outreach/send-phone-approved', payload, { headers });
  }

  checkReplies(): Observable<Record<string, unknown>> {
    return this.http.post<Record<string, unknown>>('/api/outreach/check-replies', {});
  }

  getSentMail(limit = 50): Observable<SentMailResponse> {
    const params = new HttpParams().set('limit', String(limit));
    return this.http.get<SentMailResponse>('/api/outreach/sent', { params });
  }

  getFollowups(afterDays = 3): Observable<Record<string, unknown>> {
    const params = new HttpParams().set('after_days', String(afterDays));
    return this.http.get<Record<string, unknown>>('/api/outreach/followups', { params });
  }

  getProposals(limit = 100): Observable<JobProposal[]> {
    const params = new HttpParams().set('limit', String(limit));
    return this.http.get<JobProposal[]>('/api/jobs/proposals', { params });
  }

  updateProposal(projectUrl: string, payload: { status: string; proposal_body?: string }): Observable<JobProposal> {
    return this.http.patch<JobProposal>(
      `/api/jobs/proposals/${encodeURIComponent(projectUrl)}`,
      payload,
    );
  }

  importManualJobs(payload: {
    default_source: string;
    country: 'uk' | 'us' | 'both';
    days: number;
    items: Array<{
      country: string;
      title: string;
      project_type: string;
      budget: string;
      posted_at: string;
      project_url: string;
      description: string;
    }>;
  }): Observable<{ eligible_saved: number; rejected_count: number }> {
    return this.http.post<{ eligible_saved: number; rejected_count: number }>(
      '/api/jobs/import',
      payload,
    );
  }

  getIdeas(): Observable<IdeaDossier[]> {
    return this.http.get<IdeaDossier[]>('/api/getIdea');
  }

  createIdea(payload: Partial<{
    problem: string;
    category: string;
    skills: string[];
    target_mrr_usd: number;
  }> = {}): Observable<IdeaDossier> {
    return this.http.post<IdeaDossier>('/api/getIdea', payload);
  }

  updateIdea(
    ideaKey: string,
    payload: { status: IdeaStage; chosen_angle?: string },
  ): Observable<IdeaDossier> {
    const safeKey = encodeURIComponent(ideaKey);
    return this.http.patch<IdeaDossier>(`/api/getIdea/${safeKey}`, payload);
  }

  getLocalLeadGenSites(): Observable<LocalLeadGenSite[]> {
    return this.http.get<LocalLeadGenSite[]>('/api/localLeadGen');
  }

  createLocalLeadGen(payload: {
    service: string;
    candidates: Array<{
      city: string;
      state: string;
      service: string;
      monthly_searches_estimate: number;
      competitor_companies_override?: number;
    }>;
    questions: string[];
    flat_monthly_fee_usd: number;
    connector_disclosure: string;
    no_fake_gbp_listing: true;
  }): Observable<LocalLeadGenSite> {
    return this.http.post<LocalLeadGenSite>('/api/localLeadGen', payload);
  }

  updateLocalLeadGen(
    siteKey: string,
    payload: {
      status?: LeadGenStage;
      domain_purchased?: boolean;
      google_search_console_submitted?: boolean;
      free_trial_calls_given?: number;
    },
  ): Observable<LocalLeadGenSite> {
    const safeKey = encodeURIComponent(siteKey);
    return this.http.patch<LocalLeadGenSite>(`/api/localLeadGen/${safeKey}`, payload);
  }
}
