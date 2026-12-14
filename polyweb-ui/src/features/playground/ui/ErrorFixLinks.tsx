import { Link } from "react-router"
import { errorFixLinks } from "../model/errorFixLinks"

/** Links to the page that fixes a failed call, when its message names a cause. */
export function ErrorFixLinks({ error, projectId }: { error: string; projectId: string }) {
  const links = errorFixLinks(error, projectId)
  if (links.length === 0) return null
  return (
    <p className="flex flex-wrap gap-3 text-[12px]">
      {links.map((link) => (
        <Link key={link.to} to={link.to} className="fs-link">{link.label}</Link>
      ))}
    </p>
  )
}
