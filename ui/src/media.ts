/** The media kinds (speech to text, text to speech, images, rerank; media.py on the gateway): their names, endpoints,
 * the unit each is counted in, and the price fields that apply. One place, so every page shows them alike. */

export type MediaKind = "transcription" | "speech" | "image" | "rerank";
export const MEDIA_KINDS: MediaKind[] = ["transcription", "speech", "image", "rerank"];

export const MEDIA: Record<MediaKind, { label: string; badge: string; path: string; unit: string; units: string;
  /** The price fields an admin can set for a route of this kind, in the order shown. */
  prices: [string, string][] }> = {
  transcription: { label: "Speech to text", badge: "speech to text", path: "/v1/audio/transcriptions", unit: "second", units: "seconds",
    prices: [["per_second", "Per second $"], ["audio_input", "Audio in $/M"], ["input", "Text in $/M"], ["output", "Text out $/M"]] },
  speech: { label: "Text to speech", badge: "text to speech", path: "/v1/audio/speech", unit: "character", units: "characters",
    prices: [["per_character", "Per character $"], ["per_second", "Per second spoken $"], ["input", "Text in $/M"], ["audio_output", "Audio out $/M"]] },
  image: { label: "Images", badge: "image", path: "/v1/images/generations", unit: "image", units: "images",
    prices: [["per_image", "Per image $"], ["input", "Text in $/M"], ["image_input", "Image in $/M"], ["image_output", "Image out $/M"]] },
  rerank: { label: "Rerank", badge: "rerank", path: "/v1/rerank", unit: "document", units: "documents",
    prices: [["per_query", "Per search $"], ["input", "Tokens $/M"]] },
};

export function isMedia(kind: string | null | undefined): kind is MediaKind {
  return !!kind && (MEDIA_KINDS as string[]).includes(kind);
}

/** "12.5 seconds", "1 image": a count in its kind's unit. */
export function unitsText(kind: string | null | undefined, n: number | null | undefined): string {
  if (!isMedia(kind)) return "";
  const v = n ?? 0;
  const shown = Number.isInteger(v) ? v.toLocaleString() : v.toLocaleString(undefined, { maximumFractionDigits: 1 });
  return `${shown} ${v === 1 ? MEDIA[kind].unit : MEDIA[kind].units}`;
}

/** A media route's price in words: its own unit's price, and tokens where it has them. */
export function mediaPrice(kind: MediaKind, p: Record<string, number | null | undefined>): string {
  const parts: string[] = [];
  for (const [k, label] of MEDIA[kind].prices) {
    const v = p[k];
    if (v == null || (v === 0 && (k === "input" || k === "output"))) continue;
    const name = label.replace(/ \$(\/M)?$/, "").toLowerCase();
    if (k === "per_second") parts.push(`$${(v * 60).toPrecision(2)}/min${kind === "speech" ? " spoken" : ""}`);  // as providers list it
    else if (k === "per_character") parts.push(`$${(v * 1e6).toFixed(2)}/M characters`);
    else parts.push(k.startsWith("per_") ? `$${v.toPrecision(3)} ${name}` : `$${v.toFixed(2)}/M ${name}`);
  }
  return parts.join(", ") || "free";
}
