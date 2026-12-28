import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { App } from './app';

describe('App', () => {
  let httpMock: HttpTestingController;

  beforeEach(async () => {
    await TestBed.configureTestingModule({
      imports: [App],
      providers: [provideHttpClient(), provideHttpClientTesting()],
    }).compileComponents();
    httpMock = TestBed.inject(HttpTestingController);
  });

  function flushInitialLoads(): void {
    httpMock.expectOne('/health').flush({
      status: 'ok',
      app_name: 'Test App',
      version: '0.1.0',
      environment: 'test',
      mongo_connected: true,
      counts: {},
      error: '',
    });
    httpMock.expectOne('/api/leads?limit=300').flush([
      {
        lead_key: 'local_smb_batch2:1',
        batch: 'local_smb_batch2',
        segment: 'Local',
        rank: 1,
        name: 'Crestline Dental',
        location: 'Bengaluru',
        category: 'Dental Clinic',
        channel: 'Email',
        email: 'crestline@example.org',
        email_status: 'Email Found',
        phone_or_social: '',
        website_or_link: 'https://example.org',
        problems: ['Slow mobile'],
        message_ready: 'Y',
        email_subject: 'Quick note',
        email_body: 'Hi team, sample draft.',
        offer_anchor: '',
        status: 'Not Sent',
        send_date: '',
        day3_followup: '',
        day7_followup: '',
        reply_notes: '',
        next_step: 'Send',
      },
    ]);
    httpMock.expectOne('/api/jobs/proposals?limit=100').flush([
      {
        source: 'PeoplePerHour',
        project_url: 'https://example.org/job/1',
        title: 'Next.js SaaS Fix',
        country: 'United Kingdom',
        city: 'London',
        project_type: 'fixed_price',
        budget: 'USD 900',
        proposal_count: '12',
        posted_at: '2026-12-28',
        tier: 'high',
        score: 88,
        reason: 'Strong stack match',
        proposal_body: 'Hi...',
        status: 'draft',
      },
    ]);
    httpMock.expectOne('/api/getIdea').flush([]);
    httpMock.expectOne('/api/localLeadGen').flush([]);
    httpMock.expectOne('/api/outreach/sent?limit=50').flush({
      summary: { total: 1, replied: 0, awaiting: 1 },
      items: [],
    });
  }

  it('loads data, renders dropdowns and SVG charts, and triggers GET /api/search', async () => {
    const fixture = TestBed.createComponent(App);
    fixture.detectChanges();
    flushInitialLoads();
    await fixture.whenStable();
    fixture.detectChanges();

    const el = fixture.nativeElement as HTMLElement;
    expect(el.querySelector('h1')?.textContent).toContain('Freelance Outreach & Lead Engine (Angular)');
    expect(el.querySelectorAll('svg.chart-svg').length).toBe(4);
    expect(el.textContent).toContain('Crestline Dental');

    const comp = fixture.componentInstance;
    comp.runUnifiedSearch();
    const searchReq = httpMock.expectOne('/api/search');
    expect(searchReq.request.method).toBe('GET');
    searchReq.flush({
      catalog_total: 16,
      proposals_saved: 1,
      proposals_high: 1,
      proposals_medium: 0,
      proposals_skipped: 0,
      manual_files_loaded: {},
      local_leads_discovered: 1,
      total_leads_saved: 1,
      templates_generated: 1,
      emailable_ready_count: 1,
      sources: [],
      agent_summary: {},
      leads: [],
      proposals: [],
      warnings: [],
    });
    httpMock.verify();
  });
});
