const API_URL = import.meta.env.VITE_API_URL || 'http://localhost:5000'

function authHeaders() {
  const token = localStorage.getItem('sjh_token')
  return token ? { Authorization: `Bearer ${token}` } : {}
}

// Maps a /api/jobs row (snake_case, DB shape) to the camelCase shape
// JobCard / JobListings already render.
//
// company, department, location, and applyUrl are premium fields: the
// backend now redacts them (sends null) for anyone who isn't a subscriber,
// rather than sending the real values and relying on the frontend to blur
// them with CSS. JobCard already falls back to placeholder text when these
// are falsy, so that part needs no change here. applyUrl needs one,
// though: it used to double as "is there a link at all" (`!job.applyUrl`),
// but null now also means "redacted, subscribe to see it" -- those are
// different states, so hasApplyUrl (unredacted by the backend; it's just a
// boolean, never the real URL) carries the "does a link exist" signal
// instead. See JobCard.jsx.
function mapJob(row) {
  return {
    id: row.id,
    title: row.title,
    company: row.company,
    companyType: row.company_type,
    department: row.department || '',
    location: row.location || '',
    datePosted: row.date_posted,
    otherJobsAtCompany: row.other_jobs_at_company || 0,
    companyId: row.company_id,
    status: row.status,
    reasonRejected: row.reason_rejected,
    // 0-100 "how well does this match what you searched" score, blending
    // title and description word-overlap against the typed job title. null
    // when there was no title search to score against (e.g. browsing "All
    // jobs at X" or Track Applications), in which case the card shows no
    // ring.
    matchPercent: row.search_match_percent ?? null,
    // Prefer the specific posting URL; fall back to the company's site if
    // this posting doesn't have one on file (some career-page scrapes miss
    // a per-job link). Null means either we genuinely have nowhere to send
    // them, or (see hasApplyUrl) the backend redacted it pending subscribe.
    applyUrl: row.source_url || row.company_website || null,
    // Whether *some* apply link exists on the backend, independent of
    // whether we were actually sent it -- use this, not `applyUrl`, to
    // decide between the disabled "no application link" button and the
    // blurred "subscribe to apply" one.
    hasApplyUrl: Boolean(row.has_apply_url),
  }
}

export const JOBS_PAGE_SIZE = 20

export async function fetchJobs(filters) {
  const params = new URLSearchParams()
  if (filters.title) params.set('title', filters.title)
  if (filters.postedDays) params.set('posted_days', filters.postedDays)
  if (filters.firstSeen) params.set('first_seen', filters.firstSeen)
  // Handle companyTypes as an array - append each type
  if (filters.companyTypes && filters.companyTypes.length > 0) {
    for (const companyType of filters.companyTypes) {
      params.append('company_type', companyType)
    }
  }
  if (filters.companyId) params.set('company_id', filters.companyId)
  if (filters.status) params.set('status', filters.status)
  if (filters.sort) params.set('sort', filters.sort)
  if (filters.remote && filters.remote !== 'include') params.set('remote', filters.remote)
  // Also the old flag, so an older backend still filters "Remote only".
  if (filters.remote === 'only') params.set('remote_only', '1')
  appendLocationParams(params, filters)
  for (const variantTitle of filters.variantTitles || []) {
    params.append('variant_title', variantTitle)
  }
  // The API sends at most JOBS_PAGE_SIZE jobs per request; page is 1-based.
  params.set('limit', JOBS_PAGE_SIZE)
  params.set('offset', String((Math.max(1, filters.page || 1) - 1) * JOBS_PAGE_SIZE))

  const res = await fetch(`${API_URL}/api/jobs?${params.toString()}`, {
    headers: authHeaders(),
  })
  if (!res.ok) {
    // The backend explains some failures (e.g. a search that ran too long).
    let message = `Failed to load jobs (${res.status})`
    try {
      const body = await res.json()
      if (body?.error) message = body.error
    } catch {
      // not JSON: keep the status message
    }
    const error = new Error(message)
    error.status = res.status
    throw error
  }

  const data = await res.json()
  return {
    jobs: data.jobs.map(mapJob),
    totalCount: data.total_count,
    // What the backend made of the Location box: the place it matched
    // (e.g. "Austin, TX, US") or a flag that it couldn't place it.
    locationInfo: {
      resolved: data.location_resolved || null,
      kind: data.location_kind || null,
      notFound: Boolean(data.location_not_found),
    },
  }
}

// Location box + distance slider. The radius only means something when a
// location was typed, so neither is sent otherwise.
export const DEFAULT_RADIUS_MILES = 50

function appendLocationParams(params, { location, radiusMiles } = {}) {
  const place = (location || '').trim()
  if (!place) return
  params.set('location', place)
  params.set('radius_miles', String(radiusMiles ?? DEFAULT_RADIUS_MILES))
}

async function parseErrorOr(res, fallback) {
  const body = await res.json().catch(() => null)
  return body?.error || fallback
}

export async function fetchSavedSearches() {
  const res = await fetch(`${API_URL}/api/saved-searches`, { headers: authHeaders() })
  if (!res.ok) throw new Error(await parseErrorOr(res, `Failed to load saved searches (${res.status})`))
  const data = await res.json()
  return data.saved_searches
}

export async function createSavedSearch({
  name,
  viewType = 'search',
  jobTitle,
  variantTitle,
  postedWithinDays,
  companyTypes,
  statusFilter,
  companyId,
  remoteMode,
  location,
  radiusMiles,
}) {
  const res = await fetch(`${API_URL}/api/saved-searches`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...authHeaders() },
    body: JSON.stringify({
      name,
      view_type: viewType,
      job_title: jobTitle || null,
      variant_title: variantTitle || null,
      posted_within_days: postedWithinDays || null,
      company_types: companyTypes || [],
      status_filter: statusFilter || null,
      company_id: companyId || null,
      remote_mode: remoteMode || 'include',
      // Old flag too, for a backend that predates remote_mode.
      remote_only: remoteMode === 'only',
      location: (location || '').trim() || null,
      radius_miles: (location || '').trim() ? radiusMiles ?? DEFAULT_RADIUS_MILES : null,
    }),
  })
  if (!res.ok) throw new Error(await parseErrorOr(res, `Failed to save search (${res.status})`))
  return res.json()
}

export async function deleteSavedSearch(id) {
  const res = await fetch(`${API_URL}/api/saved-searches/${id}`, {
    method: 'DELETE',
    headers: authHeaders(),
  })
  if (!res.ok && res.status !== 204) {
    throw new Error(await parseErrorOr(res, `Failed to delete saved search (${res.status})`))
  }
}

export async function setJobStatus(jobId, status, reasonRejected) {
  const res = await fetch(`${API_URL}/api/job-status/${jobId}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json', ...authHeaders() },
    body: JSON.stringify({ status, reason_rejected: reasonRejected || null }),
  })
  if (!res.ok) throw new Error(await parseErrorOr(res, `Failed to update status (${res.status})`))
  return res.json()
}

export async function clearJobStatus(jobId) {
  const res = await fetch(`${API_URL}/api/job-status/${jobId}`, {
    method: 'DELETE',
    headers: authHeaders(),
  })
  if (!res.ok && res.status !== 204) {
    throw new Error(await parseErrorOr(res, `Failed to clear status (${res.status})`))
  }
}

export async function submitContactMessage({ name, email, subject, message, website }) {
  const res = await fetch(`${API_URL}/api/contact`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name, email, subject, message, website }),
  })
  if (!res.ok) throw new Error(await parseErrorOr(res, `Failed to send message (${res.status})`))
  return res.json()
}

export async function fetchTitleVariants(title) {
  const params = new URLSearchParams({ title })
  const res = await fetch(`${API_URL}/api/title-variants?${params.toString()}`, {
    headers: authHeaders(),
  })
  if (!res.ok) {
    const error = new Error(await parseErrorOr(res, `Failed to load title variants (${res.status})`))
    error.status = res.status
    throw error
  }
  const data = await res.json()
  return data.variants
}

// How many currently-active jobs match each given title variant, scoped to
// whatever posted-days/company-type filters are applied everywhere else on
// the page -- e.g. { "Product Owner": 4, "Senior Product Manager": 0 }.
// Powers the "See Variants" pills on the Job Listings page.
export async function fetchVariantCounts(
  variantTitles,
  { postedDays, companyTypes, location, radiusMiles, remote, firstSeen } = {}
) {
  if (!variantTitles || variantTitles.length === 0) return {}
  const params = new URLSearchParams()
  for (const variantTitle of variantTitles) {
    params.append('variant_title', variantTitle)
  }
  if (postedDays) params.set('posted_days', postedDays)
  if (firstSeen) params.set('first_seen', firstSeen)
  if (companyTypes && companyTypes.length > 0) {
    for (const companyType of companyTypes) {
      params.append('company_type', companyType)
    }
  }
  if (remote && remote !== 'include') params.set('remote', remote)
  appendLocationParams(params, { location, radiusMiles })
  const res = await fetch(`${API_URL}/api/jobs/variant-counts?${params.toString()}`, {
    headers: authHeaders(),
  })
  if (!res.ok) throw new Error(await parseErrorOr(res, `Failed to load variant counts (${res.status})`))
  const data = await res.json()
  return data.counts
}

// Site-wide totals for the landing page counters -- { companyCount, jobCount }
// across every Company Database combined.
export async function fetchSiteStats() {
  const res = await fetch(`${API_URL}/api/stats`)
  if (!res.ok) throw new Error(await parseErrorOr(res, `Failed to load stats (${res.status})`))
  const data = await res.json()
  return { companyCount: data.company_count, jobCount: data.job_count }
}

// Total active jobs in each company database, unfiltered -- not scoped to
// title, posted-days, or any other search filter, e.g.
// { funded: 1025, fortune500: 1500, both: 2525 }. Drives the counts shown
// next to all three Company Database radios in the sidebar.
export async function fetchCompanyTypeCounts() {
  const res = await fetch(`${API_URL}/api/jobs/company-type-counts`, {
    headers: authHeaders(),
  })
  if (!res.ok) {
    throw new Error(await parseErrorOr(res, `Failed to load company type counts (${res.status})`))
  }
  const data = await res.json()
  return data.counts
}