/**
 * Pure URL-path resource inference for ScrapeCreators Fetch URLs, mirroring
 * backend `infer_default_fetch_resource` in `models/scrapecreators/url_matchers.py`.
 */

type PathRule = readonly [RegExp, string]
type HostRule = (host: string, path: string, params: URLSearchParams) => string | null

const LINK_IN_BIO = new Set(["linktree", "komi", "pillar", "linkbio", "linkme"])
const TWITCH_RESERVED = /^\/(videos|directory|downloads|jobs|p|settings|search|u|clips?)(\/|$)/i

const PATH_RULES: Readonly<Record<string, readonly PathRule[]>> = {
  instagram: [
    [/^\/(p|reel|tv)\/[^/]+/i, "post"], [/^\/reels\/audio\/[^/]+/i, "audio_reels"], [/^\/reels\/?$/i, "trending"],
    [/^\/reels\/[^/]+/i, "post"], [/^\/stories\/highlights\/[^/]+/i, "highlight_detail"],
    [/^\/[^/]+\/(p|reel)\/[^/]+/i, "post"], [/^\/[^/]+\/?$/i, "profile"],
  ],
  tiktok: [
    [/^\/shop\/.*(?:pdp|product)/i, "product"], [/^\/shop\//i, "shop_products"],
    [/^\/(explore|discover)(\/|$)/i, "trending"], [/^\/music\/[^/]+/i, "song"],
    [/^\/@[^/]+\/(video|photo)\/[^/]+/i, "video"], [/^\/@[^/]+\/live(\/|$)/i, "user_live"],
    [/^\/@[^/]+\/collection\/[^/]+/i, "collection_videos"], [/^\/@[^/]+\/?$/i, "profile"],
  ],
  youtube: [
    [/^\/shorts\/?$/i, "trending"], [/^\/shorts\/[^/]+/i, "video"], [/^\/live\/[^/]+/i, "video"],
    [/^\/post\/[^/]+/i, "community_post"], [/^\/(@[^/]+|(channel|c|user)\/[^/]+)/i, "channel"],
  ],
  twitter: [[/^\/i\/communities\/[^/]+/i, "community"], [/^\/(?!i\/)[^/]+\/status\/[^/]+/i, "post"], [/^\/(?!i(\/|$))[^/]+\/?$/i, "profile"]],
  reddit: [[/^\/(user|u)\/[^/]+/i, "profile"], [/^\/r\/[^/]+\/comments\/[^/]+/i, "post"], [/^\/r\/[^/]+/i, "subreddit"]],
  facebook: [
    [/^\/marketplace\/item\/[^/]+/i, "marketplace_item"], [/^\/events\/explore(\/|$)/i, "events"],
    [/^\/events\/[^/]+/i, "event_details"], [/^\/groups\/[^/]+/i, "group"], [/^\/answers\/[^/]+/i, "answers"],
    [/^\/(reel|watch|share|permalink\.php|story\.php)(\/|$)/i, "post"],
    [/^\/[^/]+\/(posts|videos|reel|photos)(\/|$)/i, "post"], [/^\/[^/]+\/?$/i, "profile"],
  ],
  linkedin: [
    [/^\/in\/[^/]+/i, "profile"], [/^\/(company|school)\/[^/]+/i, "company"],
    [/^\/(posts|feed)\/[^/]+/i, "post"], [/^\/jobs\/[^/]+/i, "job"], [/^\/ad-library\/[^/]+/i, "ad"],
  ],
  spotify: [
    [/^\/user\/[^/]+/i, "profile"], [/^\/artist\/[^/]+/i, "artist"], [/^\/track\/[^/]+/i, "track"],
    [/^\/album\/[^/]+/i, "album"], [/^\/playlist\/[^/]+/i, "playlist"], [/^\/show\/[^/]+/i, "podcast"],
  ],
  github: [[/^\/trending\/developers(\/|$)/i, "trending_developers"], [/^\/trending(\/|$)/i, "trending_repositories"], [/^\/[^/]+\/[^/]+/i, "repository"], [/^\/[^/]+\/?$/i, "profile"]],
  pinterest: [[/^\/pin\/[^/]+/i, "pin"], [/^\/ideas\/[^/]+/i, "topic"], [/^\/[^/]+\/[^/]+/i, "board"], [/^\/[^/]+\/?$/i, "profile"]],
  amazon: [[/^\/shop\/[^/]+/i, "shop"]],
  google: [[/^\/advertiser\/[^/]+\/creative\/[^/]+/i, "ad"]],
  apple_music: [[/^\/[^/]+\/artist\/[^/]+/i, "artist"], [/^\/[^/]+\/album\/[^/]+/i, "album"], [/^\/[^/]+\/song\/[^/]+/i, "track"]],
  soundcloud: [[/^\/[^/]+\/[^/]+/i, "track"], [/^\/[^/]+\/?$/i, "artist"]],
  twitch: [[/^\/[^/]+\/clip\/[^/]+/i, "clip"]],
  kick: [[/^\/[^/]+\/videos\/[^/]+/i, "video"], [/^\/[^/]+\/clips\/[^/]+/i, "clip"], [/^\/[^/]+\/?$/i, "follower_count"]],
  threads: [[/^\/[^/]+\/posts?\/[^/]+/i, "post"], [/^\/[^/]+\/?$/i, "profile"]],
  truthsocial: [[/^\/[^/]+\/posts?\/[^/]+/i, "post"], [/^\/[^/]+\/?$/i, "profile"]],
  bluesky: [[/^\/profile\/[^/]+\/post\/[^/]+/i, "post"], [/^\/profile\/[^/]+/i, "profile"]],
  telegram: [[/^\/s\/[^/]+\/\d+(\/|$)/i, "post"], [/^\/s\/[^/]+/i, "channel"], [/^\/(?!s(\/|$))[^/]+\/\d+(\/|$)/i, "post"], [/^\/(?!s(\/|$))[^/]+/i, "channel"]],
  snapchat: [[/^\/spotlight\/[^/]+/i, "spotlight"], [/^\/(@[^/]+|(add|u)\/[^/]+)/i, "profile"]],
  cosmos: [[/^\/e\/[^/]+/i, "post"], [/^\/(?!e(\/|$))[^/]+\/[^/]+/i, "cluster"], [/^\/(?!e(\/|$))[^/]+\/?$/i, "profile"]],
  flickr: [[/^\/people\/[^/]+/i, "profile"], [/^\/photos\/[^/]+\/[^/]+/i, "post"], [/^\/photos\/[^/]+/i, "profile"]],
  kwai: [[/^\/[^/]+\/video\/[^/]+/i, "post"], [/^\/[^/]+/i, "profile"]],
  rumble: [[/^\/(c|user)(\/|$)/i, "videos"], [/^\/[^/]+/i, "video"]],
}

const HOST_RULES: Readonly<Record<string, HostRule>> = {
  tiktok: (host, path, params) => {
    if (host === "library.tiktok.com" || host === "ads.tiktok.com") return params.has("ad_id") || /^\/[^/]+\/[^/]+/.test(path) ? "ad" : null
    if (host === "shop.tiktok.com") return /(?:pdp|product)/.test(path) ? "product" : "shop_products"
    return host === "vm.tiktok.com" || host === "vt.tiktok.com" ? "video" : null
  },
  youtube: (host, path, params) => (host === "youtu.be" ? "video" : /^\/watch(\/|$)/i.test(path) && params.has("v") ? "video" : /^\/playlist(\/|$)/i.test(path) && params.has("list") ? "playlist" : null),
  facebook: (host, path, params) => (host === "fb.watch" ? "post" : /^\/ads\/library(\/|$)/i.test(path) && params.has("id") ? "ad" : null),
  reddit: (host) => (host === "redd.it" || host === "v.redd.it" ? "post" : null),
  pinterest: (host) => (host === "pin.it" ? "pin" : null),
  twitch: (host, path) => (host === "clips.twitch.tv" ? "clip" : !TWITCH_RESERVED.test(path) && /^\/[^/]+\/?$/.test(path) ? "profile" : null),
  snapchat: (host, path) => (host === "t.snapchat.com" ? "spotlight" : host === "story.snapchat.com" && /^\/s\/[^/]+/i.test(path) ? "profile" : null),
  flickr: (host, path) => (host === "flic.kr" && /^\/p\/[^/]+/i.test(path) ? "post" : null),
}

function matchPath(rules: readonly PathRule[] | undefined, path: string): string | null {
  return rules?.find(([pattern]) => pattern.test(path))?.[1] ?? null
}

/** Infer the canonical default Fetch resource from a pasted URL for `platform`, or null. */
export function inferFetchResourceFromUrl(platform: string, rawUrl: string): string | null {
  const trimmed = rawUrl.trim()
  if (!trimmed) return null
  try {
    const parsed = new URL(trimmed)
    const path = parsed.pathname.replace(/\/{2,}/g, "/")
    if (path === "" || path === "/") return null
    if (LINK_IN_BIO.has(platform)) return "link_in_bio"
    return HOST_RULES[platform]?.(parsed.hostname.toLowerCase(), path, parsed.searchParams) ?? matchPath(PATH_RULES[platform], path)
  } catch {
    return null
  }
}
