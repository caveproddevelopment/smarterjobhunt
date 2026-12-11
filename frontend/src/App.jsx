import { lazy, Suspense, useEffect, useRef } from 'react'
import { Routes, Route, Navigate, useLocation } from 'react-router-dom'
import Landing from './pages/Landing'
import JobListings from './pages/JobListings'
import Login from './pages/Login'
import ResetPassword from './pages/ResetPassword'
import Profile from './pages/Profile'
import WhatIsThis from './pages/WhatIsThis'
import FAQ from './pages/FAQ'
import Pricing from './pages/Pricing'
import AboutUs from './pages/AboutUs'
import TermsOfService from './pages/TermsOfService'
import PrivacyPolicy from './pages/PrivacyPolicy'
import Blog from './pages/Blog'
import BlogPost from './pages/BlogPost'
import BlogModeration from './pages/BlogModeration'
import NotFound from './pages/NotFound'
import { AuthProvider } from './lib/auth'
import { trackPageView } from './lib/pixel'

// The rich-text editor is big and only admins use it, so it loads on demand.
const BlogEditor = lazy(() => import('./pages/BlogEditor'))

// initPixel() (main.jsx) already fires the first PageView on load. This
// covers every client-side navigation after that, since BrowserRouter never
// does a real page load.
function PixelPageViewTracker() {
  const location = useLocation()
  const isFirstRender = useRef(true)

  useEffect(() => {
    if (isFirstRender.current) {
      isFirstRender.current = false
      return
    }
    trackPageView()
  }, [location.pathname])

  return null
}

export default function App() {
  return (
    <AuthProvider>
      <PixelPageViewTracker />
      <Routes>
        <Route path="/" element={<Landing />} />
        <Route path="/home" element={<Landing />} />
        <Route path="/dashboard" element={<JobListings />} />
        <Route path="/login" element={<Login />} />
        <Route path="/reset-password" element={<ResetPassword />} />
        <Route path="/profile" element={<Profile />} />
        <Route path="/what-is-this" element={<WhatIsThis />} />
        <Route path="/faq" element={<FAQ />} />
        <Route path="/pricing" element={<Pricing />} />
        <Route path="/about" element={<AboutUs />} />
        <Route path="/terms" element={<TermsOfService />} />
        <Route path="/privacy" element={<PrivacyPolicy />} />
        <Route path="/blog" element={<Blog />} />
        <Route path="/blog/new" element={<Suspense fallback={null}><BlogEditor /></Suspense>} />
        <Route path="/blog/moderation" element={<BlogModeration />} />
        <Route path="/blog/:id/edit" element={<Suspense fallback={null}><BlogEditor /></Suspense>} />
        <Route path="/blog/:slug" element={<BlogPost />} />
        {/* Common guesses for the search page */}
        <Route path="/jobs" element={<Navigate to="/dashboard" replace />} />
        <Route path="/search" element={<Navigate to="/dashboard" replace />} />
        <Route path="*" element={<NotFound />} />
      </Routes>
    </AuthProvider>
  )
}
