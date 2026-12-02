import studentAccelerator from "../assets/student-accelerator.png"
import { Reveal } from "./ui.tsx"

/** A slim "backed by" band under the hero. */
export function Backed() {
  return (
    <section className="backed" aria-label="Backed by">
      <Reveal className="container backed-inner">
        <p className="backed-label">Backed by</p>
        <img
          className="backed-logo"
          src={studentAccelerator}
          alt="student/accelerator"
          width={180}
          height={54}
        />
        <p className="backed-note">
          Polyweb received a <b>€2,000 grant</b> from the student/accelerator at
          Leibniz Universität Hannover, funded by the Wirtschaftsförderung of
          the Region Hannover.
        </p>
      </Reveal>
    </section>
  )
}
