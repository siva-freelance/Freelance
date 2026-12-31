import { CommonModule } from '@angular/common';
import { Component, computed, HostListener, inject, OnInit, signal } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { catchError, forkJoin, of, switchMap } from 'rxjs';
import { BarChartComponent } from './components/bar-chart/bar-chart.component';
import {
  BarChartRow,
  HealthResponse,
  IdeaDossier,
  IdeaStage,
  JobProposal,
  Lead,
  LeadStatus,
  LocalLeadGenSite,
  PhoneOutreachResponse,
  SentMailResponse,
  SourceCatalogStatus,
} from './models/api.models';
import { OutreachApiService } from './services/outreach-api.service';

const STATUS_COLORS: Record<string, string> = {
  'Not Sent': '#64748b',
  Sending: '#0ea5e9',
  Sent: '#f59e0b',
  Replied: '#22c55e',
  'Call Booked': '#a855f7',
  Won: '#10b981',
  Skipped: '#ef4444',
};

const DEFAULT_SOURCES: SourceCatalogStatus[] = [
  { source: 'PeoplePerHour', url: 'https://www.peopleperhour.com/freelance-jobs/technology-programming', mode: 'automatic', status: 'pending', eligible_count: 0, note: 'Click Search Leads to scan live state', error: '' },
  { source: 'Twine', url: 'https://www.twine.net/jobs', mode: 'automatic', status: 'pending', eligible_count: 0, note: 'Click Search Leads to scan job cards', error: '' },
  { source: 'We Work Remotely', url: 'https://weworkremotely.com/categories/remote-full-stack-programming-jobs', mode: 'automatic', status: 'pending', eligible_count: 0, note: 'Public RSS feeds', error: '' },
  { source: 'Y Combinator companies', url: 'https://www.ycombinator.com/companies', mode: 'automatic_feed', status: 'pending', eligible_count: 0, note: 'Public yc-oss JSON feed', error: '' },
  { source: 'Reddit r/forhire', url: 'https://www.reddit.com/r/forhire/', mode: 'oauth_optional', status: 'auth_required', eligible_count: 0, note: 'Uses REDDIT_OAUTH_TOKEN or manual review', error: '' },
  { source: 'Freelancer.com', url: 'https://www.freelancer.com/jobs/', mode: 'oauth_optional', status: 'auth_required', eligible_count: 0, note: 'Uses FREELANCER_OAUTH_TOKEN or manual import', error: '' },
  { source: 'Product Hunt', url: 'https://www.producthunt.com/', mode: 'oauth_optional', status: 'auth_required', eligible_count: 0, note: 'Uses PRODUCTHUNT_TOKEN or manual review', error: '' },
  { source: 'Fiverr', url: 'https://www.fiverr.com/categories/programming-tech', mode: 'manual_dto', status: 'manual_only', eligible_count: 0, note: 'Import via POST /api/jobs/import', error: '' },
  { source: 'Upwork', url: 'https://www.upwork.com/nx/search/jobs/', mode: 'manual_dto', status: 'manual_only', eligible_count: 0, note: 'Import via POST /api/jobs/import', error: '' },
  { source: 'Contra', url: 'https://contra.com/opportunities', mode: 'manual_dto', status: 'manual_only', eligible_count: 0, note: 'Import via POST /api/jobs/import', error: '' },
  { source: 'Hubstaff Talent', url: 'https://hubstafftalent.net', mode: 'manual_review', status: 'manual_only', eligible_count: 0, note: 'Review manually', error: '' },
  { source: 'Guru', url: 'https://www.guru.com/d/jobs/', mode: 'manual_dto', status: 'manual_only', eligible_count: 0, note: 'Import via POST /api/jobs/import', error: '' },
  { source: 'Indie Hackers', url: 'https://www.indiehackers.com/', mode: 'manual_discovery', status: 'manual_only', eligible_count: 0, note: 'Founder discovery', error: '' },
  { source: 'Workana', url: 'https://www.workana.com/jobs?category=it-programming', mode: 'manual_dto', status: 'manual_only', eligible_count: 0, note: 'Import via POST /api/jobs/import', error: '' },
  { source: 'LinkedIn Services', url: 'https://www.linkedin.com/services/', mode: 'manual_discovery', status: 'manual_only', eligible_count: 0, note: 'Manual discovery', error: '' },
  { source: 'Crunchbase', url: 'https://www.crunchbase.com/discover/organization.companies', mode: 'manual_discovery', status: 'manual_only', eligible_count: 0, note: 'Manual discovery', error: '' },
];

@Component({
  selector: 'app-root',
  imports: [CommonModule, FormsModule, BarChartComponent],
  templateUrl: './app.html',
})
export class App implements OnInit {
  protected readonly api = inject(OutreachApiService);
  private loadSeq = 0;

  // Core state signals
  protected readonly health = signal<HealthResponse | null>(null);
  protected readonly leads = signal<Lead[]>([]);
  protected readonly proposals = signal<JobProposal[]>([]);
  protected readonly ideas = signal<IdeaDossier[]>([]);
  protected readonly leadgenSites = signal<LocalLeadGenSite[]>([]);
  protected readonly sentMail = signal<SentMailResponse>({
    summary: { total: 0, replied: 0, awaiting: 0 },
    items: [],
  });
  protected readonly sourceCatalog = signal<SourceCatalogStatus[]>(DEFAULT_SOURCES);
  protected readonly loading = signal(false);
  protected readonly actionBusy = signal(false);
  protected readonly consoleOutput = signal<string>('');
  protected readonly activeTab = signal<'leads' | 'jobs' | 'ideas' | 'leadgen'>('leads');

  // Lead & global filter dropdown signals
  protected readonly filterBatch = signal('');
  protected readonly filterCity = signal('');
  protected readonly filterCategory = signal('');
  protected readonly filterStatus = signal('');
  protected readonly filterEmailReady = signal('');
  protected readonly filterPropTier = signal('');
  protected readonly filterPropSource = signal('');
  protected readonly filterPropCountry = signal('');
  protected readonly filterKeyword = signal('');

  // Email Dispatch Log filters (Tab 1)
  protected readonly dispatchBatch = signal('');
  protected readonly dispatchReplyState = signal<'' | 'replied' | 'awaiting'>('');
  protected readonly dispatchQuery = signal('');

  // Batch outreach controls
  protected readonly sendBatchName = signal('');
  protected readonly sendLimit = signal(10);
  protected readonly statusEdits = signal<Record<string, LeadStatus>>({});
  protected readonly selectedLeadModal = signal<Lead | null>(null);
  protected readonly modalDraftLeadKey = signal<string>('');
  protected readonly modalEmail = signal('');
  protected readonly modalSubject = signal('');
  protected readonly modalBody = signal('');
  protected readonly phoneOutreachKey = signal('');
  protected readonly modalError = signal('');
  protected readonly modalWordCount = computed(() => {
    const txt = this.modalBody().trim();
    return txt ? txt.split(/\s+/).length : 0;
  });

  // Manual job import fields
  protected readonly impSource = signal('Upwork');
  protected readonly impCountry = signal<'uk' | 'us'>('uk');
  protected readonly impTitle = signal('');
  protected readonly impBudget = signal('');
  protected readonly impUrl = signal('');
  protected readonly impDate = signal(new Date().toISOString().slice(0, 10));
  protected readonly impDesc = signal('');

  // getIdea fields & selection
  protected readonly ideaProblem = signal('');
  protected readonly ideaCategory = signal('SaaS');
  protected readonly ideaMrr = signal(2500);
  protected readonly ideaSkills = signal('FastAPI, Next.js, AI Automation');
  protected readonly selectedIdeaKey = signal('');
  protected readonly ideaEditStage = signal<IdeaStage>('exploring');
  protected readonly ideaEditAngle = signal('');

  // localLeadGen fields & selection
  protected readonly lgService = signal('Roof Repair');
  protected readonly lgFee = signal(1000);
  protected readonly lgCity = signal('Bend');
  protected readonly lgState = signal('OR');
  protected readonly lgSearches = signal(720);
  protected readonly lgCompanies = signal<string>('');
  protected readonly lgQuestion = signal('How much does roof repair cost in Bend, OR?');
  protected readonly lgDisclosure = signal(
    'Disclosure: This independent site connects homeowners with licensed local service companies.',
  );
  protected readonly selectedSiteKey = signal('');

  protected readonly batchOptions = computed(() => {
    const counts = new Map<string, number>();
    for (const lead of this.leads()) {
      if (lead.batch) {
        counts.set(lead.batch, (counts.get(lead.batch) ?? 0) + 1);
      }
    }
    return Array.from(counts.entries())
      .sort(([a], [b]) => a.localeCompare(b))
      .map(([batch, count]) => ({ batch, count }));
  });

  protected readonly cityOptions = computed(() =>
    Array.from(new Set(this.leads().map((l) => l.location).filter(Boolean))).sort(),
  );

  protected readonly categoryOptions = computed(() =>
    Array.from(new Set(this.leads().map((l) => l.category || l.segment).filter(Boolean))).sort(),
  );

  protected readonly dispatchBatchOptions = computed(() =>
    Array.from(new Set(this.sentMail().items.map((s) => s.batch).filter(Boolean))).sort(),
  );

  protected readonly proposalSourceOptions = computed(() =>
    Array.from(new Set(this.proposals().map((p) => p.source).filter(Boolean))).sort(),
  );

  protected readonly filteredLeads = computed(() => {
    const batch = this.filterBatch();
    const city = this.filterCity();
    const cat = this.filterCategory();
    const status = this.filterStatus();
    const emailMode = this.filterEmailReady();
    const q = this.filterKeyword().trim().toLowerCase();

    return this.leads().filter((l) => {
      if (batch && l.batch !== batch) return false;
      if (city && l.location !== city) return false;
      if (cat && (l.category || l.segment) !== cat) return false;
      if (status && l.status !== status) return false;
      const hasEmail = Boolean(l.email && l.email.includes('@'));
      const hasDraft = Boolean(l.email_body && l.email_subject);
      const ready = hasEmail && hasDraft;
      if (emailMode === 'ready' && !ready) return false;
      if (emailMode === 'has_email' && !hasEmail) return false;
      if (emailMode === 'no_email' && hasEmail) return false;
      if (emailMode === 'drafted' && !hasDraft) return false;
      if (emailMode === 'no_draft' && hasDraft) return false;
      if (q) {
        const hay =
          `${l.name} ${l.category} ${l.location} ${l.email} ${l.batch} ${l.email_subject} ${(l.problems || []).join(' ')}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  });

  protected readonly displayedLeads = computed(() => this.filteredLeads().slice(0, 150));

  protected readonly filteredSentItems = computed(() => {
    const batch = this.dispatchBatch();
    const replyState = this.dispatchReplyState();
    const q = this.dispatchQuery().trim().toLowerCase();

    return this.sentMail().items.filter((item) => {
      if (batch && item.batch !== batch) return false;
      const hasReply = Boolean(item.replied_at);
      if (replyState === 'replied' && !hasReply) return false;
      if (replyState === 'awaiting' && hasReply) return false;
      if (q) {
        const hay = `${item.business} ${item.recipient} ${item.subject} ${item.batch}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  });

  protected readonly filteredProposals = computed(() => {
    const tier = this.filterPropTier();
    const source = this.filterPropSource();
    const country = this.filterPropCountry();
    const q = this.filterKeyword().trim().toLowerCase();

    return this.proposals().filter((p) => {
      if (tier && p.tier !== tier) return false;
      if (source && p.source !== source) return false;
      if (country && p.country !== country) return false;
      if (q) {
        const hay = `${p.title} ${p.source} ${p.country} ${p.reason}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  });

  protected readonly emailableReadyCount = computed(
    () =>
      this.leads().filter(
        (l) =>
          l.status === 'Not Sent' &&
          Boolean(l.email && l.email.includes('@')) &&
          Boolean(l.email_subject) &&
          Boolean(l.email_body),
      ).length,
  );

  protected readonly actionableProposalsCount = computed(
    () => this.proposals().filter((p) => p.tier !== 'skip').length,
  );

  protected readonly rentedMonthlyUsd = computed(() =>
    this.leadgenSites()
      .filter((s) => s.status === 'rented_monthly')
      .reduce((sum, s) => sum + (s.flat_monthly_fee_usd || 1000), 0),
  );

  protected readonly statusChartRows = computed<BarChartRow[]>(() => {
    const list = this.filteredLeads();
    const order = ['Not Sent', 'Sending', 'Sent', 'Replied', 'Call Booked', 'Won', 'Skipped'];
    return order
      .map((st) => {
        const total = list.filter((l) => l.status === st).length;
        return { label: st, total, color: STATUS_COLORS[st] ?? '#38bdf8', text: String(total) };
      })
      .filter((r) => r.total > 0);
  });

  protected readonly batchChartRows = computed<BarChartRow[]>(() => {
    const map = new Map<string, { total: number; ready: number }>();
    for (const l of this.filteredLeads()) {
      const b = l.batch || 'other';
      const entry = map.get(b) ?? { total: 0, ready: 0 };
      entry.total += 1;
      if (l.email && l.email.includes('@') && l.email_body) {
        entry.ready += 1;
      }
      map.set(b, entry);
    }
    return Array.from(map.entries())
      .slice(0, 6)
      .map(([b, c]) => ({
        label: b,
        total: c.total,
        sub: c.ready,
        color: '#38bdf8',
        text: `${c.ready}/${c.total}`,
      }));
  });

  protected readonly proposalChartRows = computed<BarChartRow[]>(() => {
    const list = this.filteredProposals();
    return [
      { label: 'HIGH tier', total: list.filter((p) => p.tier === 'high').length, color: '#22c55e', text: String(list.filter((p) => p.tier === 'high').length) },
      { label: 'MEDIUM tier', total: list.filter((p) => p.tier === 'medium').length, color: '#f59e0b', text: String(list.filter((p) => p.tier === 'medium').length) },
      { label: 'SKIP tier', total: list.filter((p) => p.tier === 'skip').length, color: '#ef4444', text: String(list.filter((p) => p.tier === 'skip').length) },
    ].filter((r) => r.total > 0);
  });

  protected readonly ventureChartRows = computed<BarChartRow[]>(() => {
    const rented10m = this.rentedMonthlyUsd() * 10;
    const siteCount = this.leadgenSites().length;
    const ideaCount = this.ideas().filter((i) => i.status !== 'dropped').length;
    const countMax = Math.max(5, siteCount, ideaCount);
    return [
      { label: '10m Goal ($10k)', total: rented10m, max: 10000, color: '#22c55e', text: `$${rented10m.toLocaleString()}/$10k` },
      { label: 'LeadGen Plans', total: siteCount, max: countMax, color: '#38bdf8', text: `${siteCount} sites` },
      { label: 'Active Ideas', total: ideaCount, max: countMax, color: '#818cf8', text: `${ideaCount} ideas` },
    ];
  });

  protected readonly selectedIdea = computed(
    () => this.ideas().find((i) => i.idea_key === this.selectedIdeaKey()) ?? null,
  );

  protected readonly selectedSite = computed(
    () => this.leadgenSites().find((s) => s.site_key === this.selectedSiteKey()) ?? null,
  );

  @HostListener('document:keydown.escape')
  onEscapeKey(): void {
    if (this.selectedLeadModal() !== null) {
      this.closeLeadModal();
    }
  }

  ngOnInit(): void {
    this.refreshDashboard();
  }

  setSendLimit(raw: number | string): void {
    const num = Math.trunc(Number(raw));
    if (!Number.isFinite(num) || num < 1) {
      this.sendLimit.set(1);
    } else if (num > 50) {
      this.sendLimit.set(50);
    } else {
      this.sendLimit.set(num);
    }
  }

  refreshDashboard(): void {
    const seq = ++this.loadSeq;
    this.loading.set(true);
    forkJoin({
      health: this.api.getHealth().pipe(catchError(() => of(null))),
      leads: this.api.getLeads(300).pipe(catchError(() => of([] as Lead[]))),
      proposals: this.api.getProposals(100).pipe(catchError(() => of([] as JobProposal[]))),
      ideas: this.api.getIdeas().pipe(catchError(() => of([] as IdeaDossier[]))),
      sites: this.api.getLocalLeadGenSites().pipe(catchError(() => of([] as LocalLeadGenSite[]))),
      sent: this.api.getSentMail(50).pipe(catchError(() => of({ summary: { total: 0, replied: 0, awaiting: 0 }, items: [] }))),
    }).subscribe((res) => {
      if (seq !== this.loadSeq) return;
      this.health.set(res.health);
      this.leads.set(res.leads);
      this.statusEdits.set({});
      this.proposals.set(res.proposals);
      this.ideas.set(res.ideas);
      this.leadgenSites.set(res.sites);
      this.sentMail.set(res.sent);

      if (!this.sendBatchName() && this.batchOptions().length > 0) {
        this.sendBatchName.set(this.batchOptions()[0].batch);
      }
      if (res.ideas.length > 0 && !this.selectedIdeaKey()) {
        this.selectIdea(res.ideas[0].idea_key);
      }
      if (res.sites.length > 0 && !this.selectedSiteKey()) {
        this.selectedSiteKey.set(res.sites[0].site_key);
      }
      this.loading.set(false);
    });
  }

  runUnifiedSearch(): void {
    if (this.loading() || this.actionBusy()) return;
    const seq = ++this.loadSeq;
    this.loading.set(true);
    this.showLog('Running GET /api/search across 16 sources, mdFiles/, OSM, and email templates...');
    this.api.runUnifiedSearch().subscribe({
      next: (res) => {
        if (seq !== this.loadSeq) return;
        this.leads.set(res.leads);
        this.statusEdits.set({});
        this.proposals.set(res.proposals);
        if (res.sources?.length) {
          this.sourceCatalog.set(res.sources);
        }
        if (!this.sendBatchName() && this.batchOptions().length > 0) {
          this.sendBatchName.set(this.batchOptions()[0].batch);
        }
        this.showLog(res);
        this.loading.set(false);
      },
      error: (err) => {
        this.showLogError(err);
        this.loading.set(false);
      },
    });
  }

  previewSearchSend(): void {
    if (this.actionBusy()) return;
    this.actionBusy.set(true);
    const batchFilter = this.filterBatch() || undefined;
    this.showLog('Running dry-run preview on POST /api/search/send...');
    this.api.sendSearchLeads({ batch: batchFilter, limit: this.sendLimit(), approved: false }).subscribe({
      next: (res) => {
        this.showLog(res);
        this.actionBusy.set(false);
      },
      error: (err) => {
        this.showLogError(err);
        this.actionBusy.set(false);
      },
    });
  }

  sendSearchApprovedAll(): void {
    if (this.actionBusy()) return;
    const batchFilter = this.filterBatch() || undefined;
    const label = batchFilter ? `batch '${batchFilter}'` : 'ready DB client leads';
    if (typeof window !== 'undefined' && !window.confirm(`Send up to ${this.sendLimit()} emails for ${label} via POST /api/search/send?`)) {
      return;
    }
    this.actionBusy.set(true);
    this.api.sendSearchLeads({ batch: batchFilter, limit: this.sendLimit(), approved: true }).subscribe({
      next: (res) => {
        this.showLog(res);
        this.actionBusy.set(false);
        if (res.sent_count > 0) this.refreshDashboard();
      },
      error: (err) => {
        this.showLogError(err);
        this.actionBusy.set(false);
      },
    });
  }

  sendBatchAction(approved: boolean): void {
    const batch = this.sendBatchName();
    const limit = this.sendLimit();
    if (!batch || this.actionBusy()) return;
    if (approved && typeof window !== 'undefined' && !window.confirm(`Send up to ${limit} approved emails for batch '${batch}'?`)) {
      return;
    }
    this.actionBusy.set(true);
    this.api.sendOutreachBatch({ batch, limit, dry_run: !approved, approved }).subscribe({
      next: (res) => {
        this.showLog(res);
        this.actionBusy.set(false);
        if (res.sent_count > 0) this.refreshDashboard();
      },
      error: (err) => {
        this.showLogError(err);
        this.actionBusy.set(false);
      },
    });
  }

  checkReplies(): void {
    if (this.actionBusy()) return;
    this.actionBusy.set(true);
    this.api.checkReplies().subscribe({
      next: (res) => {
        this.showLog(res);
        this.actionBusy.set(false);
        this.refreshDashboard();
      },
      error: (err) => {
        this.showLogError(err);
        this.actionBusy.set(false);
      },
    });
  }

  loadFollowups(): void {
    this.api.getFollowups(3).subscribe({
      next: (res) => this.showLog(res),
      error: (err) => this.showLogError(err),
    });
  }

  pendingLeadStatus(lead: Lead): LeadStatus {
    return this.statusEdits()[lead.lead_key] ?? lead.status;
  }

  setPendingLeadStatus(leadKey: string, nextStatus: LeadStatus): void {
    this.statusEdits.update((cur) => ({ ...cur, [leadKey]: nextStatus }));
  }

  saveLeadStatus(lead: Lead): void {
    if (this.actionBusy()) return;
    const status = this.pendingLeadStatus(lead);
    this.actionBusy.set(true);
    this.api.updateLeadStatus(lead.lead_key, status).subscribe({
      next: (updated) => {
        this.leads.update((items) => items.map((l) => (l.lead_key === updated.lead_key ? updated : l)));
        this.statusEdits.update((cur) => {
          const copy = { ...cur };
          delete copy[updated.lead_key];
          return copy;
        });
        this.showLog(updated);
        this.actionBusy.set(false);
      },
      error: (err) => {
        this.showLogError(err);
        this.actionBusy.set(false);
      },
    });
  }

  private normalizeDraftBody(raw: string): string {
    if (!raw || !raw.trim()) {
      return raw || '';
    }
    let cleaned = raw.replace(
      /(?:\r?\n)*[ \t]*(?:(?:best|regards),?[ \t]*\r?\n[ \t]*\[your name\]|(?:best|regards),[ \t]*\[your name\]|[—–-][ \t]*\[your name\])\s*$/i,
      '\n\nRegards,\nSiva',
    );
    if (/\[your name\]/i.test(cleaned)) {
      cleaned = cleaned.replace(/\[your name\]/gi, 'Siva');
    }
    return cleaned;
  }

  protected internationalPhone(value: string): string {
    const candidate = value.match(/\+\d[\d\s().-]{6,}\d/);
    if (!candidate) return '';
    const digits = candidate[0].replace(/\D/g, '');
    return digits.length >= 8 && digits.length <= 15 ? `+${digits}` : '';
  }

  openLeadModal(lead: Lead): void {
    this.selectedLeadModal.set(lead);
    this.modalDraftLeadKey.set(lead.lead_key);
    this.modalEmail.set(lead.email || '');
    this.modalSubject.set(lead.email_subject || '');
    this.modalBody.set(this.normalizeDraftBody(lead.email_body || ''));
    this.phoneOutreachKey.set('');
    this.modalError.set('');
  }

  closeLeadModal(): void {
    this.selectedLeadModal.set(null);
    this.modalDraftLeadKey.set('');
    this.modalEmail.set('');
    this.modalSubject.set('');
    this.modalBody.set('');
    this.phoneOutreachKey.set('');
    this.modalError.set('');
  }

  protected isModalTemplateDirty(lead: Lead): boolean {
    if (this.modalDraftLeadKey() !== lead.lead_key) {
      return false;
    }
    return (
      this.modalEmail().trim() !== (lead.email || '').trim() ||
      this.modalSubject().trim() !== (lead.email_subject || '').trim() ||
      this.modalBody().trim() !== (lead.email_body || '').trim()
    );
  }

  private buildTemplatePatchPayload(lead: Lead): { email?: string; email_subject: string; email_body: string } {
    const payload: { email?: string; email_subject: string; email_body: string } = {
      email_subject: this.modalSubject().trim(),
      email_body: this.modalBody().trim(),
    };
    const nextEmail = this.modalEmail().trim();
    if (nextEmail !== (lead.email || '').trim()) {
      payload.email = nextEmail;
    }
    return payload;
  }

  saveLeadTemplate(lead: Lead): void {
    if (this.actionBusy()) return;
    const payload = this.buildTemplatePatchPayload(lead);
    if (!payload.email_subject || !payload.email_body) {
      const msg = 'Email subject and body are both required.';
      this.modalError.set(msg);
      this.showLogError({ error: { detail: msg } });
      return;
    }
    this.modalError.set('');
    this.actionBusy.set(true);
    this.api.updateLeadTemplate(lead.lead_key, payload).subscribe({
      next: (updated) => {
        this.leads.update((items) => items.map((l) => (l.lead_key === updated.lead_key ? updated : l)));
        this.openLeadModal(updated);
        this.showLog(updated);
        this.actionBusy.set(false);
      },
      error: (err) => {
        this.modalError.set(this.formatErrorDetail(err));
        this.showLogError(err);
        this.actionBusy.set(false);
      },
    });
  }

  sendSingleLeadFromModal(lead: Lead): void {
    if (this.actionBusy()) return;
    const payload = this.buildTemplatePatchPayload(lead);
    const shouldSaveFirst = this.isModalTemplateDirty(lead);
    if (shouldSaveFirst && (!payload.email_subject || !payload.email_body)) {
      const msg = 'Email subject and body are both required before sending.';
      this.modalError.set(msg);
      this.showLogError({ error: { detail: msg } });
      return;
    }
    this.modalError.set('');
    this.actionBusy.set(true);
    const send$ = shouldSaveFirst
      ? this.api.updateLeadTemplate(lead.lead_key, payload).pipe(
          switchMap((updated) => {
            this.leads.update((items) => items.map((l) => (l.lead_key === updated.lead_key ? updated : l)));
            this.selectedLeadModal.set(updated);
            return this.api.sendSearchLeads({ lead_key: updated.lead_key, approved: true });
          }),
        )
      : this.api.sendSearchLeads({ lead_key: lead.lead_key, approved: true });

    send$.subscribe({
      next: (res) => {
        this.showLog(res);
        this.actionBusy.set(false);
        if (res.sent_count >= 1) {
          this.closeLeadModal();
          this.refreshDashboard();
        }
      },
      error: (err) => {
        this.modalError.set(this.formatErrorDetail(err));
        this.showLogError(err);
        this.actionBusy.set(false);
      },
    });
  }

  sendPhoneOutreachFromModal(lead: Lead): void {
    if (this.actionBusy()) return;
    const phone = this.internationalPhone(lead.phone_or_social);
    const message = this.modalBody().trim();
    const key = this.phoneOutreachKey().trim();
    if (!phone || !message || !key || lead.phone_outreach_status) {
      const msg = 'A +country-code phone number, message, and outreach key are required; this lead may already have a phone-send attempt.';
      this.modalError.set(msg);
      this.showLogError({ error: { detail: msg } });
      return;
    }
    if (
      typeof window !== 'undefined' &&
      !window.confirm(`Send this message to ${phone} by SMS and WhatsApp? Confirm the recipient opted in to both channels.`)
    ) {
      return;
    }
    this.modalError.set('');
    this.actionBusy.set(true);
    this.api
      .sendApprovedPhoneOutreach(
        {
          lead_key: lead.lead_key,
          message,
          approved: true,
          recipient_opted_in: true,
        },
        key,
      )
      .subscribe({
        next: (res: PhoneOutreachResponse) => {
          const updated = { ...lead, phone_outreach_status: res.status };
          this.leads.update((items) => items.map((item) => (item.lead_key === lead.lead_key ? updated : item)));
          this.selectedLeadModal.set(updated);
          this.phoneOutreachKey.set('');
          this.showLog(res);
          this.actionBusy.set(false);
          this.refreshDashboard();
        },
        error: (err) => {
          this.phoneOutreachKey.set('');
          this.modalError.set(this.formatErrorDetail(err));
          this.showLogError(err);
          this.actionBusy.set(false);
        },
      });
  }

  async copyProposalCode(proposal: JobProposal): Promise<void> {
    if (!proposal.proposal_body) return;
    try {
      await navigator.clipboard.writeText(proposal.proposal_body);
      this.showLog({ copied: true, title: proposal.title });
    } catch {
      this.showLogError({ error: { detail: 'Clipboard access is unavailable in this browser.' } });
    }
  }

  markProposalStatus(proposal: JobProposal, status: 'draft' | 'ready' | 'applied' | 'rejected' | 'skipped'): void {
    if (this.actionBusy()) return;
    this.actionBusy.set(true);
    this.api.updateProposal(proposal.project_url, { status }).subscribe({
      next: (updated) => {
        this.proposals.update((items) => items.map((item) => (
          item.project_url === updated.project_url ? updated : item
        )));
        this.showLog(updated);
        this.actionBusy.set(false);
      },
      error: (err) => {
        this.showLogError(err);
        this.actionBusy.set(false);
      },
    });
  }

  submitManualImport(): void {
    if (this.actionBusy()) return;
    this.actionBusy.set(true);
    this.api
      .importManualJobs({
        default_source: this.impSource(),
        country: this.impCountry(),
        days: 30,
        items: [
          {
            country: this.impCountry().toUpperCase(),
            title: this.impTitle(),
            project_type: 'fixed price',
            budget: this.impBudget(),
            posted_at: this.impDate(),
            project_url: this.impUrl(),
            description: this.impDesc(),
          },
        ],
      })
      .subscribe({
        next: (res) => {
          this.showLog(res);
          this.actionBusy.set(false);
          this.refreshDashboard();
        },
        error: (err) => {
          this.showLogError(err);
          this.actionBusy.set(false);
        },
      });
  }

  submitIdea(): void {
    if (this.actionBusy()) return;
    const problem = this.ideaProblem().trim();
    const skills = this.ideaSkills()
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean);
    this.actionBusy.set(true);
    const payload = problem
      ? {
          problem,
          category: this.ideaCategory(),
          skills,
          target_mrr_usd: Math.max(100, Math.trunc(Number(this.ideaMrr()) || 2000)),
        }
      : {};
    this.api
      .createIdea(payload)
      .subscribe({
        next: (idea) => {
          this.ideas.update((cur) => {
            const exists = cur.some((i) => i.idea_key === idea.idea_key);
            return exists ? cur.map((i) => (i.idea_key === idea.idea_key ? idea : i)) : [idea, ...cur];
          });
          this.selectIdea(idea.idea_key);
          this.showLog(idea);
          this.actionBusy.set(false);
        },
        error: (err) => {
          this.showLogError(err);
          this.actionBusy.set(false);
        },
      });
  }

  selectIdea(ideaKey: string): void {
    this.selectedIdeaKey.set(ideaKey);
    const match = this.ideas().find((i) => i.idea_key === ideaKey);
    if (match) {
      this.ideaEditStage.set(match.status);
      this.ideaEditAngle.set(match.chosen_angle);
    }
  }

  saveIdeaStage(): void {
    const cur = this.selectedIdea();
    if (!cur || this.actionBusy()) return;
    this.actionBusy.set(true);
    this.api
      .updateIdea(cur.idea_key, {
        status: this.ideaEditStage(),
        chosen_angle: this.ideaEditAngle(),
      })
      .subscribe({
        next: (updated) => {
          this.ideas.update((list) => list.map((i) => (i.idea_key === updated.idea_key ? updated : i)));
          this.showLog(updated);
          this.actionBusy.set(false);
        },
        error: (err) => {
          this.showLogError(err);
          this.actionBusy.set(false);
        },
      });
  }

  submitLeadGen(): void {
    if (this.actionBusy()) return;
    const rawComp = this.lgCompanies().trim();
    if (rawComp !== '' && !/^\d+$/.test(rawComp)) {
      this.consoleOutput.set('Error: Maps Companies count must be a whole number (or leave blank for live OSM lookup).');
      return;
    }
    const cand: {
      city: string;
      state: string;
      service: string;
      monthly_searches_estimate: number;
      competitor_companies_override?: number;
    } = {
      city: this.lgCity(),
      state: this.lgState(),
      service: this.lgService(),
      monthly_searches_estimate: Math.max(0, Math.trunc(Number(this.lgSearches()) || 0)),
    };
    if (rawComp !== '') {
      cand.competitor_companies_override = Number.parseInt(rawComp, 10);
    }
    this.actionBusy.set(true);
    this.api
      .createLocalLeadGen({
        service: this.lgService(),
        candidates: [cand],
        questions: this.lgQuestion().trim() ? [this.lgQuestion().trim()] : [],
        flat_monthly_fee_usd: Math.max(100, Math.trunc(Number(this.lgFee()) || 1000)),
        connector_disclosure: this.lgDisclosure(),
        no_fake_gbp_listing: true,
      })
      .subscribe({
        next: (site) => {
          this.leadgenSites.update((cur) => {
            const exists = cur.some((s) => s.site_key === site.site_key);
            return exists ? cur.map((s) => (s.site_key === site.site_key ? site : s)) : [site, ...cur];
          });
          this.selectedSiteKey.set(site.site_key);
          this.showLog(site);
          this.actionBusy.set(false);
        },
        error: (err) => {
          this.showLogError(err);
          this.actionBusy.set(false);
        },
      });
  }

  patchSelectedSite(patch: {
    status?: LocalLeadGenSite['status'];
    domain_purchased?: boolean;
    google_search_console_submitted?: boolean;
    free_trial_calls_given?: number;
  }): void {
    const cur = this.selectedSite();
    if (!cur || this.actionBusy()) return;
    this.actionBusy.set(true);
    this.api.updateLocalLeadGen(cur.site_key, patch).subscribe({
      next: (updated) => {
        this.leadgenSites.update((list) => list.map((s) => (s.site_key === updated.site_key ? updated : s)));
        this.showLog(updated);
        this.actionBusy.set(false);
      },
      error: (err) => {
        this.showLogError(err);
        this.actionBusy.set(false);
      },
    });
  }

  resetDispatchFilters(): void {
    this.dispatchBatch.set('');
    this.dispatchReplyState.set('');
    this.dispatchQuery.set('');
  }

  resetFilters(): void {
    this.filterBatch.set('');
    this.filterCity.set('');
    this.filterCategory.set('');
    this.filterStatus.set('');
    this.filterEmailReady.set('');
    this.filterPropTier.set('');
    this.filterPropSource.set('');
    this.filterPropCountry.set('');
    this.filterKeyword.set('');
  }

  private showLog(data: unknown): void {
    this.consoleOutput.set(typeof data === 'string' ? data : JSON.stringify(data, null, 2));
  }

  private formatErrorDetail(err: unknown): string {
    const e = err as { error?: { detail?: unknown }; message?: string };
    const detail = e?.error?.detail;
    if (Array.isArray(detail)) {
      return detail
        .map((item) => {
          if (item && typeof item === 'object') {
            const obj = item as { loc?: unknown[]; msg?: unknown };
            const loc = Array.isArray(obj.loc) ? obj.loc.join('.') : 'input';
            return `${loc}: ${String(obj.msg ?? JSON.stringify(item))}`;
          }
          return String(item);
        })
        .join('; ');
    }
    if (detail && typeof detail === 'object') {
      return JSON.stringify(detail);
    }
    if (detail !== undefined && detail !== null) {
      return String(detail);
    }
    return e?.message || 'Request failed';
  }

  protected showLogError(err: unknown): void {
    this.consoleOutput.set(`Error: ${this.formatErrorDetail(err)}`);
  }
}
