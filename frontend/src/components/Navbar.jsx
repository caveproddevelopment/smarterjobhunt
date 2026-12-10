import { useEffect, useState } from 'react'
import { Link, useLocation, useNavigate } from 'react-router-dom'
import logo from '../assets/logo.jpg'
import { useAuth } from '../lib/auth'

const links = [
  { label: 'What is this?', to: '/what-is-this' },
  { label: 'FAQ', to: '/faq' },
  { label: 'The Brief', to: '/blog' },
  { label: 'About us', to: '/about' },
]

export default function Navbar() {
  const { user, logout } = useAuth()
  const navigate = useNavigate()
  const location = useLocation()
  // Phone-width menu (the links row is hidden below md). Closes on any
  // navigation so it never stays open over the next page.
  const [menuOpen, setMenuOpen] = useState(false)
  useEffect(() => setMenuOpen(false), [location.pathname])

  function handleLogout() {
    setMenuOpen(false)
    logout()
    navigate('/home')
  }

  // Brand click is context-sensitive: from Job Listings it goes back to the
  // Landing page; from anywhere else (including Profile) it goes to Job
  // Listings, same as the old fixed '/dashboard' behavior.
  const brandTo = location.pathname === '/dashboard' ? '/home' : '/dashboard'

  return (
    <header className="w-full">
      <div className="mx-auto flex max-w-6xl items-center justify-between px-6 py-6">
        <Link to={brandTo} className="flex items-center gap-3">
          <img src={logo} alt="JobBeggar" className="h-10 w-10" />
          <span className="font-display text-lg font-semibold tracking-tight text-ink">
            JobBeggar
          </span>
        </Link>

        <nav className="hidden items-center gap-8 md:flex">
          {links.map((link) => (
            <Link
              key={link.label}
              to={link.to}
              className="text-sm font-medium text-ink-soft transition-colors hover:text-ink"
            >
              {link.label}
            </Link>
          ))}
          {user ? (
            <div className="flex items-center gap-4">
              <Link
                to="/profile"
                title={user.email}
                aria-label={user.email}
                className="flame-gradient flex h-9 w-9 items-center justify-center rounded-full text-xs font-semibold uppercase text-white shadow-sm shadow-ember/20 transition-transform hover:scale-[1.05]"
              >
                {user.email.slice(0, 2)}
              </Link>
              <button
                type="button"
                onClick={handleLogout}
                className="rounded-full border border-line px-5 py-2.5 text-sm font-semibold text-ink transition-colors hover:bg-mist"
              >
                Log out
              </button>
            </div>
          ) : (
            <Link
              to="/login"
              className="rounded-full flame-gradient px-5 py-2.5 text-sm font-semibold text-white shadow-sm shadow-ember/20 transition-transform hover:scale-[1.03]"
            >
              Create account / Log in
            </Link>
          )}
        </nav>

        {/* Phones: account button always visible, the other links behind ☰ */}
        <div className="flex items-center gap-2 md:hidden">
          {user ? (
            <Link
              to="/profile"
              title={user.email}
              aria-label={user.email}
              className="flame-gradient flex h-9 w-9 items-center justify-center rounded-full text-xs font-semibold uppercase text-white"
            >
              {user.email.slice(0, 2)}
            </Link>
          ) : (
            <Link
              to="/login"
              className="rounded-full flame-gradient px-4 py-2 text-sm font-semibold text-white"
            >
              Log in
            </Link>
          )}
          <button
            type="button"
            onClick={() => setMenuOpen((open) => !open)}
            aria-label={menuOpen ? 'Close menu' : 'Open menu'}
            aria-expanded={menuOpen}
            aria-controls="mobile-menu"
            className="flex h-10 w-10 items-center justify-center rounded-full border border-line text-ink"
          >
            <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
              {menuOpen ? <path d="M6 6l12 12M18 6L6 18" /> : <path d="M4 7h16M4 12h16M4 17h16" />}
            </svg>
          </button>
        </div>
      </div>

      {menuOpen && (
        <nav id="mobile-menu" className="border-y border-line bg-paper px-6 pb-4 md:hidden">
          <Link to="/dashboard" className="block py-3 text-base font-medium text-ink">
            Search jobs
          </Link>
          {links.map((link) => (
            <Link key={link.label} to={link.to} className="block py-3 text-base font-medium text-ink-soft hover:text-ink">
              {link.label}
            </Link>
          ))}
          {user ? (
            <button
              type="button"
              onClick={handleLogout}
              className="mt-2 w-full rounded-full border border-line px-5 py-2.5 text-sm font-semibold text-ink"
            >
              Log out
            </button>
          ) : (
            <Link
              to="/login"
              className="mt-2 block rounded-full flame-gradient px-5 py-2.5 text-center text-sm font-semibold text-white"
            >
              Create account / Log in
            </Link>
          )}
        </nav>
      )}
    </header>
  )
}
