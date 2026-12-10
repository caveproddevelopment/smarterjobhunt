import { useEffect } from 'react'
import { Link } from 'react-router-dom'
import Navbar from '../components/Navbar'
import Footer from '../components/Footer'
import SEO from '../components/SEO'

// Any URL no route matches (an old link, a typo) lands here instead of a
// blank page. Marked noindex so search engines don't list these addresses.
export default function NotFound() {
  useEffect(() => {
    const meta = document.createElement('meta')
    meta.setAttribute('name', 'robots')
    meta.setAttribute('content', 'noindex')
    document.head.appendChild(meta)
    return () => meta.remove()
  }, [])

  return (
    <div className="min-h-screen bg-paper">
      <SEO title="Page not found | JobBeggar" description="This page doesn't exist." path="/" />
      <Navbar />
      <main className="mx-auto flex max-w-xl flex-col items-center px-6 py-20 text-center">
        <p className="font-mono text-sm font-medium uppercase tracking-wider text-ink-soft">404</p>
        <h1 className="mt-3 font-display text-3xl font-bold tracking-tight text-ink sm:text-4xl">
          This page doesn't exist
        </h1>
        <p className="mt-4 text-base leading-relaxed text-ink-soft">
          The link may be old or mistyped. You can search jobs straight from company career pages, or go back to the home page.
        </p>
        <div className="mt-8 flex flex-wrap justify-center gap-3">
          <Link
            to="/dashboard"
            className="rounded-full flame-gradient px-6 py-3 text-sm font-semibold text-white shadow-sm shadow-ember/20"
          >
            Search jobs
          </Link>
          <Link to="/" className="rounded-full border border-line px-6 py-3 text-sm font-semibold text-ink hover:bg-mist">
            Home page
          </Link>
        </div>
      </main>
      <Footer />
    </div>
  )
}
