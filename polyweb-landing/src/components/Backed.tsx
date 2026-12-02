import studentAccelerator from "../assets/student-accelerator.png"
import { EXTERNAL } from "../data.ts"

/** A slim "backed by" band under the hero. */
export function Backed() {
  return (
    <section className="backed" aria-label="Backed by">
      <div className="container backed-inner">
        <p className="backed-label">Backed by</p>
        <a
          href="https://www.imes.uni-hannover.de/studium/lehrveranstaltungen-master/student-accelerator"
          {...EXTERNAL}
        >
          <img
            className="backed-logo"
            src={studentAccelerator}
            alt="Student Accelerator"
            width={180}
            height={54}
          />
        </a>
        <p className="backed-note">
          at <b>Leibniz Universität Hannover</b>
        </p>
      </div>
    </section>
  )
}
