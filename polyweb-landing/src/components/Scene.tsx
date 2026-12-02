/**
 * The hero backdrop: an alpine range at dusk, with eight light trails running
 * up the valley to one glow in a mountain pass. Eight providers, one route.
 * Pure SVG + CSS so it stays sharp and costs nothing to load.
 */

const W = 1440
const H = 900
const SUN = { x: 720, y: 594 }

type Pt = [number, number]

// Deterministic "random" so every render draws the same sky.
function seeded(seed: number) {
  let s = seed
  return () => {
    s = (s * 16807) % 2147483647
    return (s - 1) / 2147483646
  }
}

const rand = seeded(7)
const STARS = Array.from({ length: 70 }, () => ({
  x: rand() * W,
  y: rand() * 380,
  r: rand() * 0.9 + 0.2,
  o: rand() * 0.5 + 0.15,
}))

// Distant, hazy peaks. Tallest on the right so the skyline isn't mirrored.
const BACK: Pt[] = [
  [0, 470], [60, 452], [110, 464], [170, 406], [230, 432], [300, 470],
  [380, 442], [450, 472], [520, 404], [548, 414], [590, 462], [640, 522],
  [690, 604], [760, 604], [820, 524], [870, 472], [930, 410], [960, 424],
  [1010, 380], [1040, 394], [1100, 346], [1130, 364], [1180, 420],
  [1240, 400], [1300, 442], [1350, 420], [1400, 462], [1440, 452],
]

// The main range: a big massif on the left, a lower ridge line on the right,
// and a pass at the centre where the sun sits.
const FAR: Pt[] = [
  [0, 548], [40, 530], [78, 541], [120, 492], [146, 503], [188, 452],
  [214, 466], [252, 418], [276, 430], [318, 352], [338, 372], [362, 316],
  [384, 344], [402, 336], [436, 392], [462, 384], [500, 438], [528, 430],
  [566, 486], [604, 500], [642, 540], [676, 560], [704, 586], [720, 596],
  [738, 584], [770, 562], [800, 568], [836, 530], [858, 538], [896, 490],
  [918, 500], [958, 448], [978, 458], [1004, 420], [1030, 438],
  [1060, 470], [1094, 462], [1128, 500], [1170, 486], [1214, 520],
  [1262, 508], [1310, 540], [1360, 526], [1404, 556], [1440, 548],
]

// Indices into FAR that get a sliver of snow on the summit.
const SNOWY = [11, 9, 33, 30]

// The point lists are drawn tall for easy editing; this flattens everything
// above the pass so the peaks stay below the hero copy.
const SQUASH = 0.5

function squash(points: Pt[]): Pt[] {
  return points.map(([x, y]) => [x, y < SUN.y ? SUN.y - (SUN.y - y) * SQUASH : y])
}

function ridge(points: Pt[]) {
  const [first, ...rest] = points
  return `M${first[0]},${first[1]} ${rest.map(([x, y]) => `L${x},${y}`).join(" ")} L${W},${H} L0,${H}Z`
}

function line(points: Pt[]) {
  return `M${points.map(([x, y]) => `${x},${y}`).join(" L")}`
}

function lerp(a: Pt, b: Pt, t: number): Pt {
  return [a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t]
}

function snowCap(i: number) {
  const range = squash(FAR)
  const peak = range[i]
  const left = lerp(peak, range[i - 1], 0.55)
  const right = lerp(peak, range[i + 1], 0.45)
  const dip = lerp(peak, [peak[0], Math.max(left[1], right[1])], 0.7)
  return `M${left[0]},${left[1]} L${peak[0]},${peak[1]} L${right[0]},${right[1]} L${dip[0] + 6},${dip[1]} L${dip[0] - 4},${dip[1] - 6}Z`
}

const TRAIL_ENDS = [-260, 80, 330, 560, 880, 1110, 1360, 1700]

function trail(endX: number) {
  // A gentle curve from the bottom edge up the valley to the pass.
  const cx = (endX + SUN.x) / 2 + (endX < SUN.x ? 90 : -90)
  return `M${endX},${H + 20} Q${cx},${SUN.y + 150} ${SUN.x},${SUN.y}`
}

export function Scene() {
  return (
    <div className="scene" aria-hidden>
      <svg
        viewBox={`0 0 ${W} ${H}`}
        preserveAspectRatio="xMidYMax slice"
        className="scene-svg"
      >
        <defs>
          <linearGradient id="sky" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0" stopColor="#070a12" />
            <stop offset="0.36" stopColor="#0e1630" />
            <stop offset="0.56" stopColor="#25264a" />
            <stop offset="0.66" stopColor="#4a2c4f" />
            <stop offset="0.72" stopColor="#1a1830" />
          </linearGradient>
          <radialGradient
            id="glow"
            cx={SUN.x}
            cy={SUN.y}
            r="520"
            gradientUnits="userSpaceOnUse"
          >
            <stop offset="0" stopColor="#ffb27a" stopOpacity="0.95" />
            <stop offset="0.06" stopColor="#ff7a45" stopOpacity="0.75" />
            <stop offset="0.22" stopColor="#e8407e" stopOpacity="0.32" />
            <stop offset="0.55" stopColor="#6b3a8c" stopOpacity="0.12" />
            <stop offset="1" stopColor="#6b3a8c" stopOpacity="0" />
          </radialGradient>
          <radialGradient
            id="rim"
            cx={SUN.x}
            cy={SUN.y}
            r="460"
            gradientUnits="userSpaceOnUse"
          >
            <stop offset="0" stopColor="#ffc89a" stopOpacity="0.9" />
            <stop offset="0.35" stopColor="#ff8a5c" stopOpacity="0.35" />
            <stop offset="1" stopColor="#ff8a5c" stopOpacity="0" />
          </radialGradient>
          <linearGradient id="trail" x1="0" y1="1" x2="0" y2="0">
            <stop offset="0" stopColor="#e8407e" stopOpacity="0" />
            <stop offset="0.6" stopColor="#ff7a45" stopOpacity="0.55" />
            <stop offset="1" stopColor="#ffd2a8" stopOpacity="0.95" />
          </linearGradient>
          <linearGradient id="far" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0" stopColor="#1f2140" />
            <stop offset="0.5" stopColor="#171930" />
          </linearGradient>
          <linearGradient id="near" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0" stopColor="#141a2c" />
            <stop offset="1" stopColor="#080b12" />
          </linearGradient>
        </defs>

        <rect width={W} height={H} fill="url(#sky)" />

        {STARS.map((s, i) => (
          <circle
            key={i}
            cx={s.x}
            cy={s.y}
            r={s.r}
            fill="#dfe6ff"
            opacity={s.o}
            className={i % 5 === 0 ? "twinkle" : undefined}
            style={{ animationDelay: `${(i % 7) * 0.7}s` }}
          />
        ))}

        <circle cx={SUN.x} cy={SUN.y} r="520" fill="url(#glow)" className="sun-glow" />

        <path d={ridge(squash(BACK))} fill="#2b2a4d" opacity="0.5" />
        <path d={ridge(squash(FAR))} fill="url(#far)" />
        {SNOWY.map((i) => (
          <path key={i} d={snowCap(i)} fill="#c9c6e6" opacity="0.13" />
        ))}
        <path d={line(squash(FAR))} fill="none" stroke="url(#rim)" strokeWidth="1.2" />

        {/* foothills */}
        <path
          d="M0,688 C90,660 170,646 260,652 C350,658 410,690 520,704 C610,716 680,700 760,688 C840,676 900,690 990,706 C1090,724 1180,700 1260,684 C1340,668 1400,676 1440,684 L1440,900 L0,900Z"
          fill="#121528"
        />

        <g>
          {TRAIL_ENDS.map((x, i) => (
            <g key={x}>
              <path d={trail(x)} fill="none" stroke="#ffffff" strokeOpacity="0.06" strokeWidth="1" />
              <path
                d={trail(x)}
                fill="none"
                stroke="url(#trail)"
                strokeWidth={i === 3 ? 1.8 : 1.1}
                pathLength={100}
                className="trail-pulse"
                style={{ animationDelay: `${i * 0.9}s` }}
              />
            </g>
          ))}
        </g>

        {/* valley floor */}
        <path
          d="M0,808 C140,782 250,776 400,800 C540,822 640,834 780,812 C900,794 1010,780 1150,796 C1280,810 1370,826 1440,818 L1440,900 L0,900Z"
          fill="url(#near)"
        />

        <circle cx={SUN.x} cy={SUN.y} r="2.6" fill="#fff4e8" className="sun-core" />
      </svg>
      <div className="scene-grain" />
      <div className="scene-fade" />
    </div>
  )
}
