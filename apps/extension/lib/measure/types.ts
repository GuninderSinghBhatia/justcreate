/**
 * Exact design values read from a live page (spec §3.14, input A). Sent with page and screenshot
 * captures: `metadata.measured` to the web app, `measured` in the desktop capture message. The
 * worker's measure() (Phase 13) reads it before the model call; the model copies these values.
 *
 * Units: px for every length; colours "#rrggbb" (alpha already composited over what is beneath),
 * CSS variables "#rrggbb" or "#rrggbbaa".
 */
export const MEASURED_VERSION = 1;

export type ColorRole = 'canvas' | 'ink' | 'heading' | 'muted' | 'cta' | 'ctaText' | 'link' | 'surface' | 'border';
export type FontRole = 'display' | 'heading' | 'body' | 'label' | 'mono';
export type FontElement = 'h1' | 'h2' | 'h3' | 'body' | 'button' | 'code';

export interface MeasuredFont {
  /** The family the browser actually renders (first one in the stack that is loaded or installed). */
  family: string;
  /** The declared stack, first few entries. */
  stack: string[];
  /** webfont: a loaded @font-face; local: installed on this machine; generic: a keyword (sans-serif, system-ui). */
  source: 'webfont' | 'local' | 'generic';
  size: number;
  weight: number;
  /** px; null when the page leaves it at `normal`. */
  lineHeight: number | null;
  /** px; 0 for `normal`. */
  letterSpacing: number;
}

export interface PaletteEntry {
  hex: string;
  /** Share of the measured area this colour covers (backgrounds, text glyphs and borders together). */
  share: number;
  as: ('background' | 'text' | 'border')[];
}

export interface DomMeasured {
  version: typeof MEASURED_VERSION;
  source: 'dom';
  /** viewport: what was on screen; region: a selected rectangle; page: the whole page was saved (colours from the screen at the time). */
  scope: 'viewport' | 'region' | 'page';
  viewport: { width: number; height: number };
  colors: Partial<Record<ColorRole, string>>;
  palette: PaletteEntry[];
  /** Colour-valued custom properties on :root / html / body, brand-ish names first. */
  cssVariables: Record<string, string>;
  fonts: Partial<Record<FontRole, MeasuredFont>>;
  elements: Partial<Record<FontElement, MeasuredFont>>;
  /** Distinct font sizes in use, largest first. */
  typeScale: number[];
  rounded: Record<string, number>;
  radii: Partial<Record<'button' | 'card' | 'input' | 'image', number>>;
  spacing: Record<string, number>;
  /** 8 or 4 when most gaps/paddings are multiples of it. */
  spacingBase: 4 | 8 | null;
  contrast: { inkOnCanvas?: number; ctaTextOnCta?: number; linkOnCanvas?: number };
  /** 0–1 per group: how much of it came from direct evidence rather than fallbacks. */
  confidence: { colors: number; fonts: number; shape: number };
}

/** A pill or circle: the radius is at least half the shorter side. */
export const FULL_RADIUS = 9999;
