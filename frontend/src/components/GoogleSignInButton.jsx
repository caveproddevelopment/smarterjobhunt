import { useEffect, useRef } from 'react'

const GOOGLE_CLIENT_ID = import.meta.env.VITE_GOOGLE_CLIENT_ID

const GSI_SRC = 'https://accounts.google.com/gsi/client'

// Adds Google's sign-in script to the page the first time a button needs it,
// so pages without a Google button (the homepage, search) don't download it.
function loadGoogleScript() {
  if (window.google?.accounts?.id || document.querySelector(`script[src="${GSI_SRC}"]`)) return
  const script = document.createElement('script')
  script.src = GSI_SRC
  script.async = true
  script.defer = true
  document.head.appendChild(script)
}

// Renders Google's own "Sign in with Google" button via the Google Identity
// Services script (loaded on demand above). No extra npm package needed --
// window.google is set by that script once it finishes loading, which is
// why this polls briefly rather than assuming it's ready on mount.
export default function GoogleSignInButton({ onCredential, disabled }) {
  const containerRef = useRef(null)
  const callbackRef = useRef(onCredential)
  callbackRef.current = onCredential

  useEffect(() => {
    if (!GOOGLE_CLIENT_ID || disabled) return

    let cancelled = false
    let pollId
    loadGoogleScript()

    function render() {
      if (cancelled || !containerRef.current || !window.google?.accounts?.id) return

      window.google.accounts.id.initialize({
        client_id: GOOGLE_CLIENT_ID,
        callback: (response) => callbackRef.current(response.credential),
      })

      containerRef.current.innerHTML = ''
      window.google.accounts.id.renderButton(containerRef.current, {
        type: 'standard',
        theme: 'outline',
        size: 'large',
        shape: 'pill',
        text: 'continue_with',
        width: 360,
      })
    }

    if (window.google?.accounts?.id) {
      render()
    } else {
      pollId = setInterval(() => {
        if (window.google?.accounts?.id) {
          clearInterval(pollId)
          render()
        }
      }, 100)
    }

    return () => {
      cancelled = true
      if (pollId) clearInterval(pollId)
    }
  }, [disabled])

  if (!GOOGLE_CLIENT_ID) return null

  return <div ref={containerRef} className="flex justify-center" />
}
