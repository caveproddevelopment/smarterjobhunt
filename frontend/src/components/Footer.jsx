import { Link } from 'react-router-dom'
import { FaFacebook, FaInstagram, FaLinkedin, FaTelegram } from 'react-icons/fa6'
import logo from '../assets/logo.jpg'

const SOCIAL_LINKS = [
  { name: 'Telegram', href: 'https://t.me/jobbbeggarindia', Icon: FaTelegram },
  { name: 'LinkedIn', href: 'https://www.linkedin.com/company/jobbeggar-com', Icon: FaLinkedin },
  { name: 'Facebook', href: 'https://www.facebook.com/profile.php?id=61593830765764', Icon: FaFacebook },
  { name: 'Instagram', href: 'https://www.instagram.com/jobbeggar/', Icon: FaInstagram },
]

export default function Footer() {
  return (
    <footer className="mt-24 border-t border-line">
      <div className="mx-auto flex max-w-6xl flex-col items-center gap-4 px-6 py-10 text-sm text-ink-soft md:flex-row md:justify-between">
        <Link to="/home" className="flex items-center gap-2">
          <img src={logo} alt="JobBeggar" className="h-6 w-6" />
          <span className="font-display font-medium text-ink">JobBeggar</span>
        </Link>

        <nav className="flex items-center gap-6">
          <Link to="/terms" className="transition-colors hover:text-ink">
            Terms of Service
          </Link>
          <Link to="/privacy" className="transition-colors hover:text-ink">
            Privacy Policy
          </Link>
        </nav>

        <ul className="flex items-center gap-4" aria-label="JobBeggar on social media">
          {SOCIAL_LINKS.map(({ name, href, Icon }) => (
            <li key={name}>
              <a
                href={href}
                target="_blank"
                rel="noopener noreferrer"
                aria-label={`JobBeggar on ${name}`}
                title={name}
                className="block transition-colors hover:text-ink"
              >
                <Icon className="h-5 w-5" aria-hidden="true" />
              </a>
            </li>
          ))}
        </ul>

        <p>© {new Date().getFullYear()} JobBeggar. Close the loop on your job search.</p>
      </div>
    </footer>
  )
}
