import {
  useEffect,
  useRef,
  useState,
  type CSSProperties,
  type ReactNode,
} from "react"

/** Fades its children up once they scroll into view. */
export function Reveal({
  children,
  delay = 0,
  className = "",
  as: Tag = "div",
}: {
  children: ReactNode
  delay?: number
  className?: string
  as?: "div" | "li" | "section" | "article"
}) {
  const ref = useRef<HTMLElement>(null)
  const [shown, setShown] = useState(false)

  useEffect(() => {
    const node = ref.current
    if (!node) return
    const io = new IntersectionObserver(
      ([entry]) => {
        if (entry.isIntersecting) {
          setShown(true)
          io.disconnect()
        }
      },
      { rootMargin: "0px 0px -10% 0px" },
    )
    io.observe(node)
    return () => io.disconnect()
  }, [])

  return (
    <Tag
      ref={ref as never}
      className={`reveal ${shown ? "is-in" : ""} ${className}`}
      style={{ "--d": `${delay}ms` } as CSSProperties}
    >
      {children}
    </Tag>
  )
}

/** Small "+ LABEL" kicker above a section heading. */
export function Kicker({ children }: { children: ReactNode }) {
  return (
    <p className="kicker">
      <span aria-hidden>+</span> {children}
    </p>
  )
}

/** Two-tone heading: the first part bright, the second muted. */
export function Heading({
  lead,
  rest,
  center = false,
  as: Tag = "h2",
}: {
  lead: string
  rest?: string
  center?: boolean
  as?: "h1" | "h2"
}) {
  return (
    <Tag className={`heading ${center ? "center" : ""}`}>
      {lead}
      {rest && (
        <>
          {" "}
          <span className="muted">{rest}</span>
        </>
      )}
    </Tag>
  )
}

export function Logo() {
  return (
    <a href="#top" className="logo" aria-label="Polyweb home">
      <img src="/favicon.png" alt="" width={22} height={22} />
      <span>Polyweb</span>
    </a>
  )
}

export function Check() {
  return (
    <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden>
      <path
        d="M3.5 8.5l3 3 6-7"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.6"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  )
}

export function Cross() {
  return (
    <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden>
      <path
        d="M4.5 4.5l7 7m0-7l-7 7"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.5"
        strokeLinecap="round"
      />
    </svg>
  )
}

export function Arrow() {
  return (
    <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden>
      <path
        d="M3 8h10m-4-4l4 4-4 4"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.6"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  )
}
