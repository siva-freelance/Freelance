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
      {
        lead_key: 'agent_chennai_clinics:marina',
        batch: 'agent_chennai_clinics',
        segment: 'Local',
        rank: 2,
        name: 'Marina Health',
        location: 'Chennai',
        category: 'Cafe',
        channel: 'Phone',
        email: '',
        email_status: 'No Public Email',
        phone_or_social: '123',
        website_or_link: '',
        problems: ['No website'],
        message_ready: 'N',
        email_subject: '',
        email_body: '',
        offer_anchor: '',
        status: 'Sent',
        send_date: '',
        day3_followup: '',
        day7_followup: '',
        reply_notes: '',
        next_step: '',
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
      summary: { total: 2, replied: 1, awaiting: 1 },
      items: [
        {
          message_id: '<1@test>',
          lead_key: 'local_smb_batch2:1',
          batch: 'local_smb_batch2',
          business: 'Crestline Dental',
          recipient: 'crestline@example.org',
          subject: 'Quick note',
          sent_at: '2026-12-28T10:00:00+00:00',
          replied_at: '2026-12-28T12:00:00+00:00',
          reply_from: 'crestline@example.org',
          reply_subject: 'Re: Quick note',
          source: 'search_send',
        },
        {
          message_id: '<2@test>',
          lead_key: 'agent_chennai_clinics:marina',
          batch: 'agent_chennai_clinics',
          business: 'Marina Health',
          recipient: 'marina@example.org',
          subject: 'Idea',
          sent_at: '2026-12-28T11:00:00+00:00',
          replied_at: null,
          reply_from: '',
          reply_subject: '',
          source: 'search_send',
        },
      ],
    });
  }

  it('filters leads and email dispatch logs, renders SVG charts, and triggers GET /api/search', async () => {
    const fixture = TestBed.createComponent(App);
    fixture.detectChanges();
    flushInitialLoads();
    await fixture.whenStable();
    fixture.detectChanges();

    const el = fixture.nativeElement as HTMLElement;
    expect(el.querySelector('h1')?.textContent).toContain('Freelance Outreach & Lead Engine (Angular)');
    expect(el.querySelectorAll('svg.chart-svg').length).toBe(4);
    expect(el.textContent).toContain('Crestline Dental');
    expect(el.textContent).toContain('Marina Health');

    const comp = fixture.componentInstance as unknown as Record<string, any>;
    comp['filterCity'].set('Bengaluru');
    fixture.detectChanges();
    expect(comp['filteredLeads']().length).toBe(1);
    expect(comp['filteredLeads']()[0].name).toBe('Crestline Dental');

    comp['resetFilters']();
    comp['dispatchReplyState'].set('replied');
    fixture.detectChanges();
    expect(comp['filteredSentItems']().length).toBe(1);
    expect(comp['filteredSentItems']()[0].business).toBe('Crestline Dental');

    comp['runUnifiedSearch']();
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

  it('formats 422 errors, validates URLs, guards confirm cancel, and dispatches single-lead modal send', async () => {
    const fixture = TestBed.createComponent(App);
    fixture.detectChanges();
    flushInitialLoads();
    await fixture.whenStable();
    fixture.detectChanges();

    const comp = fixture.componentInstance as unknown as Record<string, any>;

    // (a) showLogError formats FastAPI 422 detail arrays without [object Object]
    comp['showLogError']({
      status: 422,
      error: {
        detail: [{ loc: ['body', 'limit'], msg: 'Input should be less than or equal to 50' }],
      },
    });
    fixture.detectChanges();
    expect(comp['consoleOutput']()).toContain('less than or equal to 50');
    expect(comp['consoleOutput']()).not.toContain('[object Object]');

    // (b) api.isSafeHttpUrl rejects malformed and non-HTTP schemes
    expect(comp['api'].isSafeHttpUrl('https://example.org/dental')).toBe(true);
    expect(comp['api'].isSafeHttpUrl('https://')).toBe(false);
    expect(comp['api'].isSafeHttpUrl('javascript:alert(1)')).toBe(false);

    // (c) window.confirm returning false cancels sendSearchApprovedAll before any POST
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false);
    try {
      comp['sendSearchApprovedAll']();
      expect(confirmSpy).toHaveBeenCalled();
      httpMock.expectNone('/api/search/send');
    } finally {
      confirmSpy.mockRestore();
    }

    // (d) Modal single-lead send dispatches POST /api/search/send with { lead_key, approved: true }
    const lead = comp['leads']()[0];
    comp['selectedLeadModal'].set(lead);
    fixture.detectChanges();
    comp['sendSingleLeadFromModal'](lead);

    const sendReq = httpMock.expectOne('/api/search/send');
    expect(sendReq.request.method).toBe('POST');
    expect(sendReq.request.body).toEqual({
      lead_key: 'local_smb_batch2:1',
      approved: true,
    });
    sendReq.flush({
      mode: 'live',
      approved: true,
      batch: 'local_smb_batch2',
      attempted: 1,
      sent_count: 1,
      failed_count: 0,
      results: [],
    });

    // Flush any post-send refresh requests cleanly before httpMock.verify()
    for (const req of httpMock.match('/api/leads?limit=300')) {
      req.flush([]);
    }
    for (const req of httpMock.match('/api/outreach/sent?limit=50')) {
      req.flush({ summary: { total: 0, replied: 0, awaiting: 0 }, items: [] });
    }
    for (const req of httpMock.match('/health')) {
      req.flush({
        status: 'ok',
        app_name: 'Test App',
        version: '0.1.0',
        environment: 'test',
        mongo_connected: true,
        counts: {},
        error: '',
      });
    }
    for (const req of httpMock.match('/api/jobs/proposals?limit=100')) {
      req.flush([]);
    }
    for (const req of httpMock.match('/api/getIdea')) {
      req.flush([]);
    }
    for (const req of httpMock.match('/api/localLeadGen')) {
      req.flush([]);
    }

    httpMock.verify();
  });

  it('opens draft modal to edit and save a lead mail template and chains save-before-send', async () => {
    const fixture = TestBed.createComponent(App);
    fixture.detectChanges();
    flushInitialLoads();
    await fixture.whenStable();
    fixture.detectChanges();

    const comp = fixture.componentInstance as unknown as Record<string, any>;
    const crestline = comp['leads']().find((l: any) => l.lead_key === 'local_smb_batch2:1');
    comp['openLeadModal']({
      ...crestline,
      email_body: 'Hi Crestline team,\n\nQuick demo?\n\n— [Your Name]',
    });
    expect(comp['modalBody']()).toBe('Hi Crestline team,\n\nQuick demo?\n\nRegards,\nSiva');
    expect(comp['modalBody']()).not.toContain('[Your Name]');
    comp['closeLeadModal']();

    const marina = comp['leads']().find((l: any) => l.lead_key === 'agent_chennai_clinics:marina');
    expect(marina.email_subject).toBe('');

    // Open modal on a lead without a draft yet, type subject/body/email, and click Save Template
    comp['openLeadModal'](marina);
    fixture.detectChanges();
    comp['modalEmail'].set('care@marina.test');
    comp['modalSubject'].set('Quick booking preview for Marina');
    comp['modalBody'].set('Hi Marina team, here is a clean mobile preview.');
    comp['saveLeadTemplate'](marina);

    const patchReq = httpMock.expectOne('/api/leads/agent_chennai_clinics%3Amarina/template');
    expect(patchReq.request.method).toBe('PATCH');
    expect(patchReq.request.body).toEqual({
      email: 'care@marina.test',
      email_subject: 'Quick booking preview for Marina',
      email_body: 'Hi Marina team, here is a clean mobile preview.',
    });
    const updatedMarina = {
      ...marina,
      email: 'care@marina.test',
      email_subject: 'Quick booking preview for Marina',
      email_body: 'Hi Marina team, here is a clean mobile preview.',
      message_ready: 'Y',
    };
    patchReq.flush(updatedMarina);
    fixture.detectChanges();

    expect(comp['leads']().find((l: any) => l.lead_key === 'agent_chennai_clinics:marina').email_subject).toBe(
      'Quick booking preview for Marina',
    );

    // Editing again without changing email omits unchanged email field cleanly & surfaces 400 modalError inside modal
    comp['modalSubject'].set('Bad save check');
    comp['saveLeadTemplate'](updatedMarina);
    const errPatch = httpMock.expectOne('/api/leads/agent_chennai_clinics%3Amarina/template');
    expect(errPatch.request.body).toEqual({
      email_subject: 'Bad save check',
      email_body: 'Hi Marina team, here is a clean mobile preview.',
    });
    errPatch.flush({ detail: 'compliance-only address' }, { status: 400, statusText: 'Bad Request' });
    fixture.detectChanges();
    expect(comp['modalError']()).toContain('compliance-only address');

    // Editing again & clicking Send chains PATCH /template first, then POST /api/search/send
    comp['modalSubject'].set('Final subject line');
    comp['sendSingleLeadFromModal'](comp['selectedLeadModal']());

    const preSendPatch = httpMock.expectOne('/api/leads/agent_chennai_clinics%3Amarina/template');
    expect(preSendPatch.request.method).toBe('PATCH');
    expect(preSendPatch.request.body).toEqual({
      email_subject: 'Final subject line',
      email_body: 'Hi Marina team, here is a clean mobile preview.',
    });
    preSendPatch.flush({ ...updatedMarina, email_subject: 'Final subject line' });

    const sendReq = httpMock.expectOne('/api/search/send');
    expect(sendReq.request.method).toBe('POST');
    expect(sendReq.request.body).toEqual({
      lead_key: 'agent_chennai_clinics:marina',
      approved: true,
    });
    sendReq.flush({
      mode: 'live',
      approved: true,
      batch: 'agent_chennai_clinics',
      attempted: 1,
      sent_count: 1,
      failed_count: 0,
      results: [],
    });

    for (const url of [
      '/api/leads?limit=300',
      '/api/outreach/sent?limit=50',
      '/health',
      '/api/jobs/proposals?limit=100',
      '/api/getIdea',
      '/api/localLeadGen',
    ]) {
      for (const req of httpMock.match(url)) {
        if (url === '/api/outreach/sent?limit=50') {
          req.flush({ summary: { total: 0, replied: 0, awaiting: 0 }, items: [] });
        } else if (url === '/health') {
          req.flush({ status: 'ok', app_name: 'Test', version: '0.1.0', environment: 'test', mongo_connected: true, counts: {}, error: '' });
        } else {
          req.flush([]);
        }
      }
    }

    httpMock.verify();
  });
});
