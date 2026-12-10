import { useEffect, useRef, useState } from 'react'
import { useSearchParams, useNavigate } from 'react-router-dom'
import Navbar from '../components/Navbar'
import Footer from '../components/Footer'
import FilterSidebar from '../components/FilterSidebar'
import JobCard from '../components/JobCard'
import ActiveFiltersBar from '../components/ActiveFiltersBar'
import DefaultFiltersModal from '../components/DefaultFiltersModal'
import SubscribeModal from '../components/SubscribeModal'
import AccessExpiredModal from '../components/AccessExpiredModal'
import Pagination from '../components/Pagination'
import {
  fetchJobs,
  fetchSavedSearches,
  createSavedSearch,
  deleteSavedSearch,
  setJobStatus,
  clearJobStatus,
  fetchTitleVariants,
  fetchCompanyTypeCounts,
  fetchVariantCounts,
  DEFAULT_RADIUS_MILES,
  JOBS_PAGE_SIZE,
} from '../lib/api'
import { normalizePostedDays, postedDaysLabel } from '../lib/postedDays'
import { useAuth } from '../lib/auth'
import { trackSubscribe } from '../lib/pixel'
import { COMPANY_TYPE_LABELS, DEFAULT_COMPANY_TYPE } from '../lib/companyTypes'
import { DEFAULT_REMOTE_MODE, REMOTE_CHIP_LABELS, remoteModeOf } from '../lib/remote'
import { REJECT_REASONS } from '../lib/rejectReasons'

// Shown as one-click searches while no title has been searched yet.
const POPULAR_SEARCHES = ['Software Engineer', 'Data Analyst', 'Product Manager', 'Registered Nurse', 'Sales', 'Graphic Designer']

// Describes a saved-search row (or the page's current scoped view, in the
// same shape) as a human name. Distinct per view_type since each one means
// something different to look at later, not just "a title search".
//
// For 'search'/'variant' views, the Company Database scope is folded into
// the name too -- e.g. "product manager · Funded Startups" vs "product
// manager · Fortune 500" -- so the same title bookmarked under two
// different databases gets two distinct, tellable-apart entries in the
// sidebar instead of two identically-named rows.
function buildBookmarkName(view) {
  const days = view.days ? String(view.days) : ''
  const suffix = normalizePostedDays(days) ? ` · last ${postedDaysLabel(days)}` : ''
  if (view.viewType === 'status') {
    const base = view.statusFilter === 'applied' ? 'Applied Jobs' : view.statusFilter === 'rejected' ? 'Rejected Jobs' : 'Neither Jobs'
    const title = (view.title || '').trim()
    const named = title ? `${base} · ${title}` : base
    if (view.statusFilter !== 'neither') return named
    // "Neither" keeps every sidebar filter, so they go in the name too --
    // otherwise two Neither bookmarks with different filters would clash.
    return `${named}${suffix}${filterLabels(view)}`
  }
  if (view.viewType === 'company') {
    return `All jobs at ${view.companyName}`
  }
  if (view.viewType === 'variant') {
    return `${view.variantTitle}${suffix}${filterLabels(view)}`
  }
  return `${(view.title || '').trim() || 'All jobs'}${suffix}${filterLabels(view)}`
}

// " · Funded Startups · Austin, TX (50 mi) · Remote only" for a view's
// Company Database / location / remote filters.
function filterLabels(view) {
  const companyTypeLabels = (view.companyTypes || []).map((type) => COMPANY_TYPE_LABELS[type])
  const dbLabel = companyTypeLabels.length > 0 ? ` · ${companyTypeLabels.join(', ')}` : ''
  const place = (view.location || '').trim()
  const locationLabel = place ? ` · ${place} (${view.radiusMiles ?? DEFAULT_RADIUS_MILES} mi)` : ''
  const remoteLabel = REMOTE_CHIP_LABELS[view.remote] ? ` · ${REMOTE_CHIP_LABELS[view.remote]}` : ''
  return `${dbLabel}${locationLabel}${remoteLabel}`
}

export default function JobListings() {
  const [searchParams, setSearchParams] = useSearchParams()
  const navigate = useNavigate()
  const { user, updateDefaultFilters, refreshUser } = useAuth()
  // Landed here from Stripe / Razorpay after setting up payment. The
  // payment webhook that switches the account to 'pro' usually arrives a
  // moment later, so: poll for it, say what's happening, and don't flash
  // the "subscription required" popup in the meantime.
  const checkoutSuccess = searchParams.get('checkout') === 'success'
  const [checkoutBanner, setCheckoutBanner] = useState(checkoutSuccess ? 'pending' : null)
  const checkoutPendingRef = useRef(checkoutSuccess)
  // refreshUser gets a new identity on every render; keep the latest one in
  // a ref so the polling effect below doesn't restart each time it runs.
  const refreshUserRef = useRef(refreshUser)
  refreshUserRef.current = refreshUser
  const sidebarRef = useRef(null)
  const appliedUserDefaultsRef = useRef(false)
  // A landing-page badge links here as e.g. ?company_type=fortune500 --
  // only honor it when it's one of the real, known databases, so a
  // malformed/unknown value quietly falls back to the default instead of
  // producing a broken-looking filter state.
  // HyperPosting links say ?segment= instead of ?company_type= -- same thing.
  const companyTypeParam = searchParams.get('company_type') || searchParams.get('segment')
  const linkedCompanyType =
    companyTypeParam && COMPANY_TYPE_LABELS[companyTypeParam] ? companyTypeParam : null
  // HyperPosting links also carry ?location=<city> and ?firstseen=YYYY-MM-DD
  // (jobs our scraper first saw that day). A malformed date is ignored.
  const linkedLocation = (searchParams.get('location') || '').trim()
  const firstSeenParam = (searchParams.get('firstseen') || '').trim()
  const linkedFirstSeen = /^\d{4}-\d{2}-\d{2}$/.test(firstSeenParam) ? firstSeenParam : ''

  const [filters, setFilters] = useState({
    title: searchParams.get('title') || '',
    postedDays: '',
    companyTypes: linkedCompanyType ? [linkedCompanyType] : [DEFAULT_COMPANY_TYPE],
    remote: DEFAULT_REMOTE_MODE,
    location: linkedLocation,
    radiusMiles: DEFAULT_RADIUS_MILES,
    firstSeen: linkedFirstSeen,
  })
  const [appliedFilters, setAppliedFilters] = useState(filters)
  // What the backend made of the Location box for the current results --
  // { resolved: "Austin, TX, US", kind, notFound } -- see fetchJobs.
  const [locationInfo, setLocationInfo] = useState({ resolved: null, kind: null, notFound: false })
  const [savedSearches, setSavedSearches] = useState([])
  const [statusByJob, setStatusByJob] = useState({})
  const [jobs, setJobs] = useState([])
  const [totalCount, setTotalCount] = useState(0)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState(null)
  const [bookmarkError, setBookmarkError] = useState(null)
  const [showDefaultsModal, setShowDefaultsModal] = useState(false)
  const [showSubscribeModal, setShowSubscribeModal] = useState(false)
  // Pro subscribers (including those still inside their 7-day Stripe trial,
  // which already sets plan='pro' with subscription_status='trialing' --
  // see USER_FIELDS in routes/auth.py) have access; everyone else doesn't.
  // Anyone can search by title, but only subscribers see full job details
  // and can Apply -- the API sends non-subscribers job titles only.
  const canApply = !!user // free for every signed-in user
  const [showAccessExpiredModal, setShowAccessExpiredModal] = useState(false)
  const [savingDefaults, setSavingDefaults] = useState(false)
  const [titleVariants, setTitleVariants] = useState([])
  const [titleVariantsLoading, setTitleVariantsLoading] = useState(false)
  // Whether the "See Variants" pill panel in ActiveFiltersBar is expanded.
  const [showVariants, setShowVariants] = useState(false)
  // job_count per variant title -- { "Product Owner": 4, ... } -- fetched
  // lazily the first time the panel is opened for a given title/filters
  // combo, not preloaded on every keystroke.
  const [variantCounts, setVariantCounts] = useState({})
  const [variantCountsLoading, setVariantCountsLoading] = useState(false)
  // The title|||postedDays|||companyTypes combo variantCounts was last
  // fetched for, so re-opening the panel without anything else changing
  // reuses what's already loaded instead of re-fetching.
  const variantCountsKeyRef = useRef(null)
  // Total active jobs in each of the three Company Database options --
  // { funded, fortune500, indianmajor, all } -- unfiltered (not scoped to title,
  // postedDays, or anything else), fetched once on mount.
  const [companyTypeCounts, setCompanyTypeCounts] = useState({})
  const [companyTypeCountsLoading, setCompanyTypeCountsLoading] = useState(false)
  // Which title-variant view (if any) the listing below is currently scoped
  // to -- set via a "See Variants" pill (handleSelectVariant) or restored
  // from a saved bookmark (handleApplySearch). null means the normal
  // combined title+variants view.
  const [selectedVariant, setSelectedVariant] = useState(null)
  // Set when "See them all" is clicked on a job card — scopes the listing
  // to every job at that one company, ignoring title/variant/postedDays
  // filters entirely. Mutually exclusive with selectedVariant.
  const [selectedCompany, setSelectedCompany] = useState(null)
  // Set from the sidebar's "Track Applications" radios (applied / rejected
  // / neither / tracked = both). Scopes the listing to the user's marked
  // jobs. With a searched job title it's only the jobs under that title
  // (e.g. "Applied" + "developer" = developer jobs you applied to); with no
  // title it's every job you've marked. Other filters (days, companies,
  // remote, location) don't apply here. Stays on when a new title is
  // searched. Mutually exclusive with selectedVariant and selectedCompany.
  const [selectedStatus, setSelectedStatus] = useState(null)
  // A job title is required to search. The one no-title list besides the
  // scoped views above is a Company Database opened from a landing-page
  // badge (?company_type=...) -- this stays true until the visitor runs
  // their own search.
  const [badgeBrowse, setBadgeBrowse] = useState(
    Boolean(linkedCompanyType) && !searchParams.get('title'),
  )
  const [titleError, setTitleError] = useState(null)
  // 1-based page of results; the API sends JOBS_PAGE_SIZE (20) at a time.
  const [page, setPage] = useState(1)
  // Sort dropdown above the list: 'newest' (default) or 'match' (best match
  // first). Remembered in this browser.
  const [sortBy, setSortBy] = useState(() => {
    try {
      return localStorage.getItem('jb_sort') === 'match' ? 'match' : 'newest'
    } catch {
      return 'newest'
    }
  })
  function changeSort(value) {
    setSortBy(value)
    setPage(1)
    try {
      localStorage.setItem('jb_sort', value)
    } catch {
      // storage blocked: just don't remember it
    }
  }
  // Which view the current page number belongs to -- when the view changes,
  // paging starts again from page 1.
  const pageViewKeyRef = useRef(null)
  const listTopRef = useRef(null)
  const needsTitle =
    !selectedStatus && !selectedCompany && !selectedVariant && !appliedFilters.title.trim() && !badgeBrowse
  // Tracks the title+postedDays combo the current titleVariants were
  // fetched for, so toggling selectedVariant alone doesn't re-trigger that
  // fetch when nothing else actually changed.
  const variantsKeyRef = useRef(null)
  // job.id -> DOM node for whichever job cards are currently rendered.
  // Populated via a callback ref on each card's wrapper below; used by
  // handleJumpToTitleMatch to scroll a specific card into view.
  const jobCardRefs = useRef({})
  // Briefly highlighted after "Jump to the best-matching job" so the
  // person can actually spot which card it landed on.
  const [highlightedJobId, setHighlightedJobId] = useState(null)
  const highlightTimeoutRef = useRef(null)

  useEffect(() => {
    const viewKey = JSON.stringify([appliedFilters, selectedVariant, selectedCompany, selectedStatus, badgeBrowse])
    if (pageViewKeyRef.current !== null && pageViewKeyRef.current !== viewKey && page !== 1) {
      pageViewKeyRef.current = viewKey
      setPage(1) // re-runs this effect for page 1
      return
    }
    pageViewKeyRef.current = viewKey

    let cancelled = false
    setLoading(true)
    setError(null)
    setBookmarkError(null)

    async function run() {
      // Only re-fetch titleVariants when the title or posted-days filter
      // actually changed. Toggling selectedVariant alone (e.g. "Return to
      // Full List") reuses what's already loaded instead of re-fetching.
      const variantsKey = `${appliedFilters.title}|||${appliedFilters.postedDays}|||${(appliedFilters.companyTypes || []).join(',')}`
      const filtersChanged = variantsKeyRef.current !== variantsKey

      let variants = titleVariants
      if (filtersChanged) {
        variants = []
        if (appliedFilters.title) {
          setTitleVariantsLoading(true)
          try {
            variants = await fetchTitleVariants(appliedFilters.title)
          } catch {
            variants = []
          } finally {
            if (!cancelled) setTitleVariantsLoading(false)
          }
        }
        if (cancelled) return
        setTitleVariants(variants)
        variantsKeyRef.current = variantsKey
      }

      // selectedStatus (Track Applications) takes priority over everything:
      // it's the user's marked-job history, not a search, so it ignores
      // title/variant/company/postedDays/companyTypes entirely. Next,
      // selectedCompany means every job at that company, full stop. Then a
      // selected variant scopes to ONLY that variant's jobs (title left out
      // entirely, no OR'ing with the other variants). With nothing
      // selected, it's the normal combined title + all-variants view.
      const statusTitle = (appliedFilters.title || '').trim()
      const jobParams = selectedStatus === 'neither'
        ? {
            // "Neither" = jobs you haven't marked yet, i.e. a normal search
            // minus your tracked jobs, so every sidebar filter applies
            // (location/distance, posted date, company lists, remote).
            ...appliedFilters,
            title: statusTitle,
            variantTitles: statusTitle ? variants : [],
            status: selectedStatus,
          }
        : selectedStatus
        ? {
            title: statusTitle,
            variantTitles: statusTitle ? variants : [],
            postedDays: '',
            companyTypes: [],
            remote: DEFAULT_REMOTE_MODE,
            status: selectedStatus,
          }
        : selectedCompany
          ? { title: '', postedDays: '', companyTypes: [], remote: DEFAULT_REMOTE_MODE, companyId: selectedCompany.id }
          : selectedVariant
            ? {
                title: '',
                postedDays: appliedFilters.postedDays,
                companyTypes: appliedFilters.companyTypes,
                remote: appliedFilters.remote,
                location: appliedFilters.location,
                radiusMiles: appliedFilters.radiusMiles,
                firstSeen: appliedFilters.firstSeen,
                variantTitles: [selectedVariant],
              }
            : { ...appliedFilters, variantTitles: variants }

      // No title and not one of the allowed no-title views: nothing to
      // search yet, so don't ask the API (it would refuse anyway).
      if (needsTitle) {
        jobCardRefs.current = {}
        setJobs([])
        setTotalCount(0)
        setLocationInfo({ resolved: null, kind: null, notFound: false })
        setLoading(false)
        return
      }

      try {
        const { jobs: results, totalCount: total, locationInfo: placeInfo } = await fetchJobs({ ...jobParams, page, sort: sortBy })
        if (cancelled) return
        jobCardRefs.current = {}
        setJobs(results)
        setLocationInfo(placeInfo)
        setTotalCount(total)
        setStatusByJob((prev) => {
          const next = { ...prev }
          for (const job of results) {
            if (job.status) next[job.id] = { value: job.status, reason: job.reasonRejected || '' }
          }
          return next
        })
      } catch (err) {
        if (!cancelled) {
          // Right after checkout the account may not be 'pro' yet -- the
          // refetch once it is (canApply below) replaces this.
          if (err.status === 402) {
            if (!checkoutPendingRef.current) setShowAccessExpiredModal(true)
          }
          else setError(err.message)
        }
      } finally {
        if (!cancelled) setLoading(false)
      }
    }

    run()

    return () => {
      cancelled = true
    }
    // canApply: re-fetch when the account becomes 'pro' (e.g. just after
    // checkout) so full job details replace the title-only results.
  }, [appliedFilters, selectedVariant, selectedCompany, selectedStatus, badgeBrowse, page, canApply, sortBy])

  // After checkout: poll /me until the payment webhook has made the account
  // 'pro' (about 20 seconds at most), then confirm, fire the pixel's
  // Subscribe event once, and drop ?checkout from the URL so a reload
  // doesn't repeat any of it.
  useEffect(() => {
    if (!checkoutSuccess) return
    if (user?.plan === 'pro') {
      checkoutPendingRef.current = false
      setCheckoutBanner('done')
      trackSubscribe(user.billing_interval)
      setSearchParams(
        (prev) => {
          const next = new URLSearchParams(prev)
          next.delete('checkout')
          return next
        },
        { replace: true },
      )
      return
    }
    let tries = 0
    const timer = setInterval(() => {
      tries += 1
      refreshUserRef.current()
      if (tries >= 13) {
        clearInterval(timer)
        checkoutPendingRef.current = false
        setCheckoutBanner('slow')
      }
    }, 1500)
    return () => clearInterval(timer)
  }, [checkoutSuccess, user?.plan, user?.billing_interval, setSearchParams])

  // Fetches per-variant job counts for the "See Variants" popup, lazily --
  // only once it's actually open, and only re-fetching when the title,
  // posted-days, or Company Database scope it was fetched for no longer
  // matches what's currently applied. Includes the original searched title
  // itself alongside the 15 variants, so the popup can show a count on
  // that pill too, not just the variants.
  useEffect(() => {
    if (!showVariants || titleVariants.length === 0) return
    const key = `${appliedFilters.title}|||${appliedFilters.postedDays}|||${(appliedFilters.companyTypes || []).join(',')}|||${appliedFilters.location || ''}|||${appliedFilters.radiusMiles}|||${appliedFilters.remote}|||${appliedFilters.firstSeen || ''}`
    if (variantCountsKeyRef.current === key) return

    let cancelled = false
    setVariantCountsLoading(true)
    const titlesToCount = appliedFilters.title ? [appliedFilters.title, ...titleVariants] : titleVariants
    fetchVariantCounts(titlesToCount, {
      postedDays: appliedFilters.postedDays,
      companyTypes: appliedFilters.companyTypes,
      location: appliedFilters.location,
      radiusMiles: appliedFilters.radiusMiles,
      remote: appliedFilters.remote,
      firstSeen: appliedFilters.firstSeen,
    })
      .then((counts) => {
        if (cancelled) return
        setVariantCounts(counts)
        variantCountsKeyRef.current = key
      })
      .catch(() => {
        if (!cancelled) setVariantCounts({})
      })
      .finally(() => {
        if (!cancelled) setVariantCountsLoading(false)
      })

    return () => {
      cancelled = true
    }
  }, [
    showVariants,
    titleVariants,
    appliedFilters.title,
    appliedFilters.postedDays,
    appliedFilters.companyTypes,
    appliedFilters.location,
    appliedFilters.radiusMiles,
    appliedFilters.remote,
    appliedFilters.firstSeen,
  ])

  // Total jobs per company database, unfiltered -- fetched once on mount
  // (not tied to title/postedDays/companyType at all), since it's meant to
  // show the overall size of each database, not a per-search count.
  useEffect(() => {
    let cancelled = false
    setCompanyTypeCountsLoading(true)
    fetchCompanyTypeCounts()
      .then((counts) => {
        if (!cancelled) setCompanyTypeCounts(counts)
      })
      .catch(() => {
        if (!cancelled) setCompanyTypeCounts({})
      })
      .finally(() => {
        if (!cancelled) setCompanyTypeCountsLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [])

  useEffect(() => {
    if (!user) {
      setSavedSearches([])
      return
    }
    fetchSavedSearches()
      .then(setSavedSearches)
      .catch(() => setSavedSearches([]))
  }, [user])

  useEffect(() => {
    if (!user || appliedUserDefaultsRef.current) return
    appliedUserDefaultsRef.current = true

    // If the user arrived here with a title or company database from the
    // landing page (or any other explicit ?title=/?company_type= link),
    // that takes priority — don't let saved account defaults overwrite it.
    if (searchParams.get('title') || linkedCompanyType || linkedLocation || linkedFirstSeen) return

    // Coming back: pre-fill their last title search (saved by the backend
    // on every search), falling back to the default title they set.
    const lastTitle = (user.last_search_title || '').trim()
    if (user.has_set_default_filters || lastTitle) {
      const seeded = {
        title: lastTitle || user.default_job_title || '',
        postedDays: normalizePostedDays(user.default_posted_within_days),
        companyTypes: filters.companyTypes || [DEFAULT_COMPANY_TYPE],
        remote: DEFAULT_REMOTE_MODE,
        location: '',
        radiusMiles: DEFAULT_RADIUS_MILES,
      }
      // Restore the exact variant list that search used, instead of
      // fetching it again -- mark it as already loaded for these filters
      // (same key format as the fetch effect below).
      const lastVariants = Array.isArray(user.last_search_variants) ? user.last_search_variants : []
      if (lastTitle && lastVariants.length > 0) {
        setTitleVariants(lastVariants)
        variantsKeyRef.current = `${seeded.title}|||${seeded.postedDays}|||${seeded.companyTypes.join(',')}`
      }
      setFilters(seeded)
      setAppliedFilters(seeded)
    } else {
      setShowDefaultsModal(true)
    }
  }, [user, searchParams])

  function handleSaveDefaults(newFilters) {
    setSavingDefaults(true)
    updateDefaultFilters(newFilters)
      .then(() => {
        const withRemote = { remote: DEFAULT_REMOTE_MODE, ...newFilters }
        setFilters(withRemote)
        setAppliedFilters(withRemote)
        setSelectedVariant(null)
        setSelectedCompany(null)
        setSelectedStatus(null)
        setShowDefaultsModal(false)
      })
      .catch((err) => setError(err.message))
      .finally(() => setSavingDefaults(false))
  }

  function handleSkipDefaults() {
    setSavingDefaults(true)
    updateDefaultFilters({ title: '', postedDays: '' })
      .then(() => setShowDefaultsModal(false))
      .catch((err) => setError(err.message))
      .finally(() => setSavingDefaults(false))
  }

  function handleActiveFiltersChange(newFilters) {
    // Removing chips keeps a badge's Company Database view going, as long
    // as a database is still picked; otherwise a title is needed again.
    setBadgeBrowse((prev) => prev && !newFilters.title && (newFilters.companyTypes || []).length > 0)
    setFilters(newFilters)
    setAppliedFilters(newFilters)
    setSelectedVariant(null)
    setSelectedCompany(null)
    setSelectedStatus(null)
    setShowVariants(false)
  }

  function handleFilterChange(newFilters) {
    if (titleError && newFilters.title.trim()) setTitleError(null)
    setFilters(newFilters)
  }

  function handleUpdateListings() {
    // A job title is required -- there's no "all titles" search. Anyone
    // can search; for non-subscribers the API only returns job titles and
    // the rest of each card stays blurred.
    // Exception: in a Track Applications view an empty title is fine -- it
    // means "every job I've marked", not "every job".
    if (!filters.title.trim() && !selectedStatus) {
      setTitleError('Enter a job title to search.')
      return
    }
    setTitleError(null)
    setBadgeBrowse(false)
    // New object every time, so pressing Search again always re-runs it.
    setAppliedFilters({ ...filters })
    setSelectedVariant(null)
    setSelectedCompany(null)
    scrollToResultsOnPhone()
    // A picked Applied / Rejected / Neither stays on: the new title is
    // searched within it. "All" (or Return to Full List) leaves it.
    setShowVariants(false)
  }

  // On phones the Search Panel sits above the results and fills the screen,
  // so after a search jump down to the results.
  function scrollToResultsOnPhone() {
    if (window.matchMedia?.('(max-width: 767px)').matches) {
      setTimeout(() => listTopRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' }), 0)
    }
  }

  // A popular-search button in the empty state: same as typing the title
  // and pressing Update Search.
  function searchForTitle(title) {
    const next = { ...filters, title }
    setTitleError(null)
    setBadgeBrowse(false)
    setFilters(next)
    setAppliedFilters(next)
    setSelectedVariant(null)
    setSelectedCompany(null)
    setShowVariants(false)
    scrollToResultsOnPhone()
  }

  // "See them all" on a job card scopes the listing to every job at that
  // company. { id, name } -- id drives the exact backend filter, name is
  // just for the "Current View: All jobs at X" label. Clicking it again
  // (or from another card at the same company) is a shortcut back to the
  // full list, same as a variant pill.
  function handleSeeCompanyJobs(companyId, companyName) {
    if (!companyId) return
    setSelectedVariant(null)
    setSelectedStatus(null)
    setSelectedCompany((prev) => (prev?.id === companyId ? null : { id: companyId, name: companyName }))
  }

  function handlePageChange(nextPage) {
    setPage(nextPage)
    listTopRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' })
  }

  function handleToggleVariants() {
    setShowVariants((prev) => !prev)
  }

  // Clicking a variant pill in the "See Variants" panel scopes the listing
  // to ONLY that variant's jobs, same as restoring a variant bookmark.
  // Mutually exclusive with selectedCompany/selectedStatus, same rule as
  // everywhere else a view gets picked.
  function handleSelectVariant(variantTitle) {
    setSelectedCompany(null)
    setSelectedStatus(null)
    setSelectedVariant(variantTitle)
    setShowVariants(false)
  }

  // The sidebar's "Track Applications" radios. Picking one shows the
  // user's marked jobs of that kind under the searched title, or across
  // every search when no title has been searched.
  function handleSelectStatus(value) {
    setSelectedVariant(null)
    setSelectedCompany(null)
    setSelectedStatus(value)
  }

  // Clicking the "Title" chip's label (not its ×) jumps to whichever job in
  // the current list best matches what was typed, instead of clearing the
  // filter: an exact title match if one exists, otherwise the job with the
  // highest search-match %.
  function handleJumpToTitleMatch() {
    if (!jobs.length) return
    const target = appliedFilters.title.trim().toLowerCase()
    let best = jobs.find((job) => job.title.trim().toLowerCase() === target)
    if (!best) {
      for (const job of jobs) {
        if (typeof job.matchPercent !== 'number') continue
        if (!best || job.matchPercent > best.matchPercent) best = job
      }
    }
    if (!best) return
    const node = jobCardRefs.current[best.id]
    node?.scrollIntoView({ behavior: 'smooth', block: 'center' })
    setHighlightedJobId(best.id)
    if (highlightTimeoutRef.current) clearTimeout(highlightTimeoutRef.current)
    highlightTimeoutRef.current = setTimeout(() => setHighlightedJobId(null), 1800)
  }

  function handleReturnToFullList() {
    setSelectedVariant(null)
    setSelectedCompany(null)
    setSelectedStatus(null)
  }

  function getStatus(jobId) {
    return statusByJob[jobId] || { value: null, reason: '' }
  }

  // Whether a job with this status still belongs in the list on screen.
  // The normal ("All") list shows every job; "Neither" only unmarked ones;
  // Applied / Rejected only jobs marked that way.
  function belongsInView(value) {
    if (selectedStatus === 'applied') return value === 'applied'
    if (selectedStatus === 'rejected') return value === 'rejected'
    if (selectedStatus === 'tracked') return Boolean(value)
    if (selectedStatus === 'neither') return !value
    // The normal ("All") list keeps every job; marking one just updates it.
    return true
  }

  // The last job that left the list, so the notice can offer Undo and (for
  // Rejected) the reason picker the removed card no longer shows.
  // { job, index, status, previous }
  const [movedJob, setMovedJob] = useState(null)
  const movedTimerRef = useRef(null)

  function dismissMoved() {
    clearTimeout(movedTimerRef.current)
    setMovedJob(null)
  }

  function keepMovedOpen() {
    clearTimeout(movedTimerRef.current)
    movedTimerRef.current = setTimeout(() => setMovedJob(null), 12000)
  }

  // A new list replaces the old one: the notice no longer applies.
  useEffect(() => {
    clearTimeout(movedTimerRef.current)
    setMovedJob(null)
  }, [appliedFilters, selectedVariant, selectedCompany, selectedStatus, page])

  function setStatus(jobId, status) {
    if (!user) {
      navigate('/login')
      return
    }
    const previous = getStatus(jobId)
    setStatusByJob((prev) => ({ ...prev, [jobId]: status }))
    if (status.value) {
      setJobStatus(jobId, status.value, status.reason).catch((err) => setError(err.message))
    }
    if (!belongsInView(status.value)) {
      // Take it out of the list right away.
      const index = jobs.findIndex((j) => j.id === jobId)
      if (index === -1) return
      const job = jobs[index]
      setJobs((prev) => prev.filter((j) => j.id !== jobId))
      setTotalCount((n) => Math.max(0, n - 1))
      setMovedJob({ job, index, status, previous })
      keepMovedOpen()
    }
  }

  function setMovedReason(reason) {
    if (!movedJob) return
    const status = { ...movedJob.status, reason }
    setStatusByJob((prev) => ({ ...prev, [movedJob.job.id]: status }))
    setJobStatus(movedJob.job.id, status.value, reason).catch((err) => setError(err.message))
    setMovedJob({ ...movedJob, status })
    keepMovedOpen()
  }

  function undoMoved() {
    if (!movedJob) return
    const { job, index, previous } = movedJob
    dismissMoved()
    setStatusByJob((prev) => ({ ...prev, [job.id]: previous }))
    const req = previous.value
      ? setJobStatus(job.id, previous.value, previous.reason)
      : clearJobStatus(job.id)
    req.catch((err) => setError(err.message))
    if (belongsInView(previous.value)) {
      setJobs((prev) => (prev.some((j) => j.id === job.id)
        ? prev
        : [...prev.slice(0, index), job, ...prev.slice(index)]))
      setTotalCount((n) => n + 1)
    }
  }

  function handleDeleteSearch(id) {
    deleteSavedSearch(id)
      .then(() => setSavedSearches((prev) => prev.filter((search) => search.id !== id)))
      .catch((err) => setError(err.message))
  }

  // A single descriptor for whichever view is currently on screen, in the
  // same shape a saved_searches row comes back in. Drives both which
  // bookmark (if any) is already saved for the current view, and what gets
  // sent to the API when saving a new one — so those two things can never
  // drift out of sync with each other.
  const sidebarFilters = {
    days: appliedFilters.postedDays,
    companyTypes: appliedFilters.companyTypes,
    remote: appliedFilters.remote || DEFAULT_REMOTE_MODE,
    location: (appliedFilters.location || '').trim(),
    radiusMiles: appliedFilters.radiusMiles ?? DEFAULT_RADIUS_MILES,
  }
  const currentView = selectedStatus === 'neither'
    ? { viewType: 'status', statusFilter: 'neither', title: (appliedFilters.title || '').trim(), ...sidebarFilters }
    : selectedStatus
    ? { viewType: 'status', statusFilter: selectedStatus, title: (appliedFilters.title || '').trim() }
    : selectedCompany
      ? { viewType: 'company', companyId: selectedCompany.id, companyName: selectedCompany.name }
      : selectedVariant
        ? {
            viewType: 'variant',
            variantTitle: selectedVariant,
            title: appliedFilters.title,
            days: appliedFilters.postedDays,
            companyTypes: appliedFilters.companyTypes,
            remote: appliedFilters.remote || DEFAULT_REMOTE_MODE,
            location: (appliedFilters.location || '').trim(),
            radiusMiles: appliedFilters.radiusMiles ?? DEFAULT_RADIUS_MILES,
          }
        : {
            viewType: 'search',
            title: appliedFilters.title,
            days: appliedFilters.postedDays,
            companyTypes: appliedFilters.companyTypes,
            remote: appliedFilters.remote || DEFAULT_REMOTE_MODE,
            location: (appliedFilters.location || '').trim(),
            radiusMiles: appliedFilters.radiusMiles ?? DEFAULT_RADIUS_MILES,
          }

  const bookmarkedSearch = savedSearches.find((search) => {
    if (search.view_type !== currentView.viewType) return false
    if (currentView.viewType === 'status' && currentView.statusFilter !== 'neither') {
      return search.status_filter === currentView.statusFilter && (search.job_title || '') === currentView.title
    }
    if (currentView.viewType === 'status' && search.status_filter !== 'neither') return false
    if (currentView.viewType === 'company') {
      return search.company_id === currentView.companyId
    }
    const sameDays = String(search.posted_within_days || '') === String(currentView.days || '')
    // Compare company types as arrays - sort both for consistent comparison
    const searchCompanyTypes = [...(search.company_types || [])].sort()
    const currentCompanyTypes = [...(currentView.companyTypes || [])].sort()
    const sameCompanyTypes =
      searchCompanyTypes.length === currentCompanyTypes.length &&
      searchCompanyTypes.every((type, idx) => type === currentCompanyTypes[idx])
    const sameRemote = remoteModeOf(search.remote_mode, search.remote_only) === currentView.remote
    // Location matches case-insensitively; the distance only matters when
    // there is a location.
    const savedPlace = (search.location || '').trim().toLowerCase()
    const samePlace =
      savedPlace === currentView.location.toLowerCase() &&
      (!savedPlace || Number(search.radius_miles ?? DEFAULT_RADIUS_MILES) === Number(currentView.radiusMiles))
    const sameFilters = sameDays && sameCompanyTypes && sameRemote && samePlace
    if (currentView.viewType === 'variant') {
      return (search.variant_title || '') === currentView.variantTitle && sameFilters
    }
    return (search.job_title || '') === (currentView.title || '') && sameFilters
  })

  function handleToggleBookmark() {
    if (!user) {
      navigate('/login')
      return
    }
    setBookmarkError(null)
    if (bookmarkedSearch) {
      handleDeleteSearch(bookmarkedSearch.id)
      return
    }
    createSavedSearch({
      name: buildBookmarkName(currentView),
      viewType: currentView.viewType,
      jobTitle: currentView.viewType === 'company' ? null : currentView.title,
      variantTitle: currentView.viewType === 'variant' ? currentView.variantTitle : null,
      postedWithinDays: currentView.viewType === 'company' ? null : currentView.days || null,
      companyTypes: currentView.viewType === 'company' ? undefined : currentView.companyTypes,
      statusFilter: currentView.viewType === 'status' ? currentView.statusFilter : null,
      companyId: currentView.viewType === 'company' ? currentView.companyId : null,
      // Remote dropdown and Location/Distance apply to title searches and
      // Neither (undefined for the other views; the server ignores them).
      remoteMode: currentView.remote,
      location: currentView.location,
      radiusMiles: currentView.radiusMiles,
    })
      .then((saved) => setSavedSearches((prev) => [saved, ...prev]))
      .catch((err) => setBookmarkError(err.message))
  }

  // Clicking a bookmarked search in the sidebar restores the EXACT view it
  // was saved under, not just an approximation of it — a variant bookmark
  // re-enters the same drilled-down variant view (not a plain title search
  // for that variant's name), a company bookmark goes straight back to
  // that company's "See them all" list, and a status bookmark re-enters
  // Track Applications on the same radio.
  function handleApplySearch(search) {
    if (search.view_type === 'status' && search.status_filter !== 'neither') {
      // Older status bookmarks have no title: they show every marked job.
      const withTitle = { ...appliedFilters, title: search.job_title || '' }
      setFilters(withTitle)
      setAppliedFilters(withTitle)
      setBadgeBrowse(false)
      setSelectedVariant(null)
      setSelectedCompany(null)
      setSelectedStatus(search.status_filter)
      return
    }
    if (search.view_type === 'company') {
      setSelectedVariant(null)
      setSelectedStatus(null)
      setSelectedCompany({ id: search.company_id, name: search.company_name || 'this company' })
      return
    }
    const applied = {
      title: search.job_title || '',
      postedDays: normalizePostedDays(search.posted_within_days),
      companyTypes: search.company_types || [DEFAULT_COMPANY_TYPE],
      remote: remoteModeOf(search.remote_mode, search.remote_only),
      location: search.location || '',
      radiusMiles: search.location ? Number(search.radius_miles ?? DEFAULT_RADIUS_MILES) : DEFAULT_RADIUS_MILES,
    }
    setFilters(applied)
    setAppliedFilters(applied)
    setBadgeBrowse(false)
    setSelectedCompany(null)
    // A Neither bookmark restores all its sidebar filters, then the radio.
    setSelectedStatus(search.view_type === 'status' ? 'neither' : null)
    setSelectedVariant(search.view_type === 'variant' ? search.variant_title || '' : null)
  }

  function scrollToFilters() {
    sidebarRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' })
  }

  return (
    <div className="min-h-screen bg-paper">
      <Navbar />

      {showDefaultsModal && (
        <DefaultFiltersModal
          onSave={handleSaveDefaults}
          onSkip={handleSkipDefaults}
          saving={savingDefaults}
        />
      )}

      {showSubscribeModal && <SubscribeModal onClose={() => setShowSubscribeModal(false)} />}

      {checkoutBanner && (
        <div className="mx-auto mt-4 max-w-6xl px-6">
          <div
            role="status"
            className="flex items-start justify-between gap-3 rounded-lg border border-line bg-mist px-4 py-3 text-sm"
          >
            <p className={checkoutBanner === 'done' ? 'text-moss' : 'text-ink-soft'}>
              {checkoutBanner === 'pending' && 'Payment set up — finishing your subscription, one moment…'}
              {checkoutBanner === 'done' && "You're all set! Your free week has started — happy job hunting."}
              {checkoutBanner === 'slow' &&
                'Your payment went through, but your subscription is taking a little longer to activate. Refresh in a minute, or check Profile → Billing.'}
            </p>
            {checkoutBanner !== 'pending' && (
              <button
                type="button"
                onClick={() => setCheckoutBanner(null)}
                className="shrink-0 text-xs font-medium text-ember hover:text-flame"
              >
                Dismiss
              </button>
            )}
          </div>
        </div>
      )}

      {showAccessExpiredModal && (
        <AccessExpiredModal onClose={() => setShowAccessExpiredModal(false)} />
      )}

      <main className="mx-auto max-w-6xl px-6 pb-16 pt-8">
        <div className="flex flex-col items-stretch gap-6 md:flex-row">
          <div ref={sidebarRef} className="border border-line p-5 md:w-72 md:shrink-0">
            <FilterSidebar
              filters={filters}
              onFilterChange={handleFilterChange}
              titleError={titleError}
              onUpdateListings={handleUpdateListings}
              savedSearches={savedSearches}
              onApplySearch={handleApplySearch}
              onDeleteSearch={handleDeleteSearch}
              loggedIn={Boolean(user)}
              selectedStatus={selectedStatus}
              onSelectStatus={handleSelectStatus}
              companyTypeCounts={companyTypeCounts}
              companyTypeCountsLoading={companyTypeCountsLoading}
            />
          </div>

          <div ref={listTopRef} className="min-w-0 flex-1 scroll-mt-4 border border-line">
            <div className="relative border-b border-line py-4 text-center">
              <div className="mb-2 flex flex-col items-end gap-1 px-4 md:absolute md:right-4 md:top-4 md:mb-0 md:px-0">
                <button
                  type="button"
                  onClick={handleToggleBookmark}
                  className="flex items-center gap-1.5 text-xs font-medium text-ink-soft hover:text-ink"
                >
                  <span
                    aria-hidden="true"
                    className={`text-xl leading-none ${bookmarkedSearch ? 'text-ember' : 'text-ink-soft'}`}
                  >
                    {bookmarkedSearch ? '★' : '☆'}
                  </span>
                  Bookmark Search
                </button>
                {bookmarkError && (
                  <p className="max-w-[200px] text-right text-xs text-ember">{bookmarkError}</p>
                )}
              </div>
              <h1 className="text-xl font-semibold text-ink">Job Listings</h1>
              <button
                type="button"
                onClick={scrollToFilters}
                className="mt-1 text-sm text-ember underline decoration-line underline-offset-2 hover:text-flame md:hidden"
              >
                Search Criteria
              </button>
              {!loading && !needsTitle && (
                <p className="mt-1 text-xs text-ink-soft">
                  {totalCount > JOBS_PAGE_SIZE
                    ? `Showing ${((page - 1) * JOBS_PAGE_SIZE + 1).toLocaleString()}–${Math.min(page * JOBS_PAGE_SIZE, totalCount).toLocaleString()} of ${totalCount.toLocaleString()} jobs`
                    : `${totalCount.toLocaleString()} Job${totalCount === 1 ? '' : 's'} in current search`}
                </p>
              )}
              {!needsTitle && (
                <label className="mt-2 inline-flex items-center gap-2 text-xs text-ink-soft">
                  Sort:
                  <select
                    value={sortBy}
                    onChange={(e) => changeSort(e.target.value)}
                    aria-label="Sort jobs"
                    className="border border-line bg-paper px-2 py-1 text-xs text-ink focus:border-ink-soft focus:outline-none"
                  >
                    <option value="newest">Newest to oldest</option>
                    <option value="match">Best match first</option>
                  </select>
                </label>
              )}
              {!loading && locationInfo.notFound && (
                <p className="mx-auto mt-1 max-w-md px-4 text-xs text-ember">
                  Couldn't find "{appliedFilters.location}", so location isn't filtering these
                  results. Try a city, US state or country.
                </p>
              )}
            </div>

            <ActiveFiltersBar
              filters={appliedFilters}
              onChange={handleActiveFiltersChange}
              onJumpToTitleMatch={handleJumpToTitleMatch}
              selectedVariant={selectedVariant}
              selectedCompany={selectedCompany}
              selectedStatus={selectedStatus}
              onReturnToFullList={handleReturnToFullList}
              titleVariants={titleVariants}
              titleVariantsLoading={titleVariantsLoading}
              showVariants={showVariants}
              onToggleVariants={handleToggleVariants}
              variantCounts={variantCounts}
              variantCountsLoading={variantCountsLoading}
              onSelectVariant={handleSelectVariant}
              scopedCount={loading ? null : totalCount}
              locationInfo={locationInfo}
            />

            {error ? (
              <div className="border border-dashed border-line m-5 p-10 text-center text-sm text-ink-soft">
                Couldn't load job listings ({error}). Check that the backend is running and
                reachable.
              </div>
            ) : needsTitle ? (
              <div className="border border-dashed border-line m-5 p-8 text-center text-sm text-ink-soft">
                <p>Enter a job title in the Search Panel and click Update Search, or try one of these:</p>
                <div className="mt-4 flex flex-wrap justify-center gap-2">
                  {POPULAR_SEARCHES.map((title) => (
                    <button
                      key={title}
                      type="button"
                      onClick={() => searchForTitle(title)}
                      className="rounded-full border border-line bg-white px-4 py-2 text-sm font-medium text-ink transition-colors hover:border-ink-soft"
                    >
                      {title}
                    </button>
                  ))}
                </div>
              </div>
            ) : !loading && jobs.length === 0 ? (
              <div className="border border-dashed border-line m-5 p-10 text-center text-sm text-ink-soft">
                No roles match those filters yet. Try widening your search or checking
                back after the next scrape.
              </div>
            ) : (
              <div className="divide-y divide-line">
                {jobs.map((job, index) => (
                  <div
                    key={job.id}
                    ref={(el) => {
                      jobCardRefs.current[job.id] = el
                    }}
                    className={
                      job.id === highlightedJobId
                        ? 'ring-2 ring-inset ring-ember transition-shadow'
                        : ''
                    }
                  >
                    <JobCard
                      job={job}
                      status={getStatus(job.id)}
                      onStatusChange={(status) => setStatus(job.id, status)}
                      shaded={index % 2 === 1}
                      canApply={canApply}
                      onRequireSubscription={() => setShowSubscribeModal(true)}
                      onSeeCompanyJobs={handleSeeCompanyJobs}
                    />
                  </div>
                ))}
              </div>
            )}

            {!error && !needsTitle && (
              <Pagination
                page={page}
                totalPages={Math.ceil(totalCount / JOBS_PAGE_SIZE)}
                onPageChange={handlePageChange}
              />
            )}
          </div>
        </div>
      </main>

      {movedJob && (
        <div role="status" aria-live="polite"
          className="fixed inset-x-0 bottom-4 z-40 mx-auto flex w-[min(640px,calc(100%-2rem))] flex-wrap items-center gap-x-4 gap-y-2 rounded-xl bg-ink px-4 py-3 text-sm text-white shadow-xl"
          onMouseEnter={keepMovedOpen}>
          <span className="min-w-0 flex-1">
            Moved to <strong>{movedJob.status.value === 'applied' ? 'Applied' : 'Rejected'}</strong>:{' '}
            <span className="text-white/80">{movedJob.job.title}{movedJob.job.company ? ` at ${movedJob.job.company}` : ''}</span>
          </span>
          {movedJob.status.value === 'rejected' && (
            <select aria-label="Reason rejected" value={movedJob.status.reason || ''}
              onChange={(e) => setMovedReason(e.target.value)}
              className="rounded-md border border-white/30 bg-ink px-2 py-1 text-xs text-white">
              <option value="">Add a reason…</option>
              {REJECT_REASONS.map((r) => <option key={r} value={r}>{r}</option>)}
            </select>
          )}
          <button type="button" onClick={undoMoved} className="font-semibold text-spark underline underline-offset-2">
            Undo
          </button>
          <button type="button" onClick={dismissMoved} aria-label="Dismiss" className="text-white/60 hover:text-white">
            &times;
          </button>
        </div>
      )}

      <Footer />
    </div>
  )
}
