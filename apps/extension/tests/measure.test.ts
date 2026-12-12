import { describe, expect, it } from 'vitest';
import { analyze, fit, MEASURED_MAX_BYTES, type Samples, type TextSample } from '../lib/measure/analyze';
import { blend, chroma, contrast, parseColor, parseVariableColor, toHex } from '../lib/measure/color';
import { parseFontStack } from '../lib/measure/dom';
import { FULL_RADIUS, type MeasuredFont } from '../lib/measure/types';
import { captureMessages, type CaptureMessage } from '../lib/native/protocol';

const hexOf = (value: string) => {
  const c = parseColor(value);
  return c ? toHex(c) : null;
};

describe('colour parsing', () => {
  it('reads the legacy and modern rgb/hsl/hex forms', () => {
    expect(hexOf('rgb(17, 24, 39)')).toBe('#111827');
    expect(hexOf('rgba(255, 0, 0, 0.5)')).toBe('#ff0000');
    expect(parseColor('rgba(255, 0, 0, 0.5)')!.a).toBe(0.5);
    expect(hexOf('rgb(37 99 235 / 50%)')).toBe('#2563eb');
    expect(hexOf('#abc')).toBe('#aabbcc');
    expect(toHex(parseColor('#11223380')!, true)).toBe('#11223380');
    expect(hexOf('hsl(0 100% 50%)')).toBe('#ff0000');
    expect(hexOf('hsl(220, 14%, 96%)')).toBe('#f3f4f6');
    expect(parseColor('transparent')!.a).toBe(0);
  });

  it('converts oklch, oklab, lab, lch and display-p3 to sRGB', () => {
    expect(hexOf('oklch(0.628 0.2577 29.23)')).toBe('#ff0000');
    expect(hexOf('oklch(62.8% 0.2577 29.23deg)')).toBe('#ff0000');
    expect(hexOf('oklab(0.452 -0.0325 -0.3115)')).toBe('#0000ff');
    expect(hexOf('lab(54.29 80.8 69.89)')).toBe('#ff0000');
    expect(hexOf('lch(54.29 106.84 40.85)')).toBe('#ff0000');
    expect(hexOf('color(srgb 1 0.5 0)')).toBe('#ff8000');
    // p3 red is outside sRGB: clamped
    expect(hexOf('color(display-p3 1 0 0)')).toBe('#ff0000');
    expect(hexOf('color(display-p3 0.6 0.6 0.6)')).toBe('#999999'); // greys are the same in both
    expect(hexOf('oklch(1 0 0)')).toBe('#ffffff');
  });

  it("returns null for what it can't read", () => {
    expect(parseColor('color-mix(in srgb, red, blue)')).toBeNull();
    expect(parseColor('var(--x)')).toBeNull();
    expect(parseColor('12px')).toBeNull();
    expect(parseColor('#12')).toBeNull();
  });

  it('reads colour components kept in CSS variables', () => {
    expect(toHex(parseVariableColor('222.2 47.4% 11.2%')!)).toBe('#0f172a');
    expect(toHex(parseVariableColor('37 99 235')!)).toBe('#2563eb');
    expect(parseVariableColor('1rem')).toBeNull();
  });

  it('composites, measures contrast and chroma', () => {
    const half = parseColor('rgba(0, 0, 0, 0.5)')!;
    expect(toHex(blend(half, parseColor('#ffffff')!))).toBe('#808080');
    expect(contrast(parseColor('#000')!, parseColor('#fff')!)).toBeCloseTo(21, 5);
    expect(contrast(parseColor('#777')!, parseColor('#fff')!)).toBeCloseTo(4.48, 2);
    expect(chroma(parseColor('#808080')!)).toBe(0);
    expect(chroma(parseColor('#ff0000')!)).toBe(1);
  });
});

describe('font stacks', () => {
  it('splits on commas outside quotes', () => {
    expect(parseFontStack('"Inter Variable", "Helvetica, Neue", system-ui, sans-serif')).toEqual([
      'Inter Variable',
      'Helvetica, Neue',
      'system-ui',
      'sans-serif',
    ]);
    expect(parseFontStack("'Söhne', ui-sans-serif")).toEqual(['Söhne', 'ui-sans-serif']);
  });
});

const font = (over: Partial<MeasuredFont> = {}): MeasuredFont => ({
  family: 'Inter',
  stack: ['Inter', 'sans-serif'],
  source: 'webfont',
  size: 16,
  weight: 400,
  lineHeight: 24,
  letterSpacing: 0,
  ...over,
});

const text = (over: Partial<TextSample>): TextSample => ({
  color: '#111827',
  area: 1000,
  chars: 100,
  kind: 'body',
  element: 'body',
  font: font(),
  top: 500,
  ...over,
});

function samples(over: Partial<Samples> = {}): Samples {
  return {
    scope: 'viewport',
    viewport: { width: 1280, height: 800 },
    scopeArea: 1280 * 800,
    rootBackground: '#ffffff',
    points: [...Array(500).fill('#ffffff'), ...Array(100).fill('#f3f4f6'), ...Array(40).fill(null)],
    texts: [
      text({ color: '#111827', area: 40000, chars: 2000 }),
      text({ color: '#6b7280', area: 8000, chars: 400, font: font({ size: 14, lineHeight: 20 }) }),
      text({ color: '#0f172a', kind: 'heading', element: 'h1', area: 9000, chars: 30, top: 120, font: font({ family: 'Fraunces', size: 56, weight: 700, lineHeight: 60, letterSpacing: -1.12 }) }),
      text({ color: '#0f172a', kind: 'heading', element: 'h2', area: 4000, chars: 40, top: 900, font: font({ family: 'Fraunces', size: 32, weight: 600, lineHeight: 40 }) }),
      text({ color: '#2563eb', kind: 'link', element: null, area: 3000, chars: 120 }),
      text({ color: '#ffffff', kind: 'button', element: null, area: 2250, chars: 20, buttonBg: '#2563eb', font: font({ size: 15, weight: 600 }) }),
      text({ color: '#0f172a', kind: 'code', element: null, area: 500, chars: 60, font: font({ family: 'JetBrains Mono', size: 13 }) }),
    ],
    borders: [
      { color: '#e5e7eb', area: 5000 },
      { color: '#d1d5db', area: 800 },
    ],
    buttons: [
      { bg: '#2563eb', text: '#ffffff', area: 160 * 44, top: 400 },
      { bg: '#f3f4f6', text: '#111827', area: 200 * 44, top: 400 }, // bigger, but grey
      { bg: null, text: '#2563eb', area: 120 * 40, top: 400 },
    ],
    blocks: [
      { color: '#f3f4f6', area: 60000, card: true },
      { color: '#fafafa', area: 90000, card: false },
    ],
    radii: [
      ...Array(6).fill({ px: 8, full: false, kind: 'button' }),
      ...Array(4).fill({ px: 12, full: false, kind: 'card' }),
      ...Array(3).fill({ px: 4, full: false, kind: 'input' }),
      { px: 22, full: true, kind: 'button' },
      { px: 100, full: true, kind: 'image' },
      { px: 7, full: false, kind: 'other' }, // used once: not part of the scale
    ],
    gaps: [8, 8, 16, 16, 16, 24, 24, 32],
    paddings: [8, 8, 12, 12, 16, 16, 16, 16, 24, 24, 48, 48],
    variables: { '--primary': '#2563eb', '--background': '#ffffff' },
    ...over,
  };
}

describe('analyze', () => {
  it('assigns colour roles from the page', () => {
    const m = analyze(samples());
    expect(m.colors).toEqual({
      canvas: '#ffffff',
      ink: '#111827',
      muted: '#6b7280',
      heading: '#0f172a',
      link: '#2563eb',
      cta: '#2563eb',
      ctaText: '#ffffff',
      surface: '#f3f4f6',
      border: '#e5e7eb',
    });
    expect(m.contrast.inkOnCanvas).toBeCloseTo(17.74, 1);
    expect(m.contrast.ctaTextOnCta).toBeCloseTo(5.17, 1);
    expect(m.confidence.colors).toBe(1);
    expect(m.source).toBe('dom');
    expect(m.version).toBe(1);
  });

  it('weights the palette by area and labels how each colour is used', () => {
    const m = analyze(samples());
    expect(m.palette[0]).toEqual({ hex: '#ffffff', share: expect.closeTo(500 / 640 + 2250 / (1280 * 800), 4), as: ['background', 'text'] });
    expect(m.palette[1].hex).toBe('#f3f4f6');
    expect(m.palette.length).toBeLessThanOrEqual(12);
  });

  it('takes the covering background as canvas when the body is hidden under an app root', () => {
    const m = analyze(samples({ rootBackground: '#ffffff', points: [...Array(400).fill('#0b0b0f'), ...Array(100).fill('#ffffff')] }));
    expect(m.colors.canvas).toBe('#0b0b0f');
  });

  it('falls back to white with less confidence when nothing sets a background', () => {
    const m = analyze(samples({ rootBackground: null, points: [], buttons: [], texts: [] }));
    expect(m.colors.canvas).toBe('#ffffff');
    expect(m.confidence.colors).toBeLessThan(0.5);
    // the CTA comes from the --primary variable when no filled button is on screen
    expect(m.colors.cta).toBe('#2563eb');
  });

  it('builds the type scale with the font roles', () => {
    const m = analyze(samples());
    expect(m.fonts.display).toMatchObject({ family: 'Fraunces', size: 56, weight: 700, lineHeight: 60, letterSpacing: -1.12 });
    expect(m.fonts.heading).toMatchObject({ family: 'Fraunces', size: 32 });
    expect(m.fonts.body).toMatchObject({ family: 'Inter', size: 16, lineHeight: 24 });
    expect(m.fonts.label).toMatchObject({ size: 15, weight: 600 });
    expect(m.fonts.mono).toMatchObject({ family: 'JetBrains Mono', size: 13 });
    expect(m.elements.h1).toEqual(m.fonts.display);
    expect(m.elements.h3).toBeUndefined();
    expect(m.typeScale).toEqual([56, 32, 16, 15, 14, 13]);
    expect(m.confidence.fonts).toBe(1);
  });

  it('uses the largest heading as display when there is no h1', () => {
    const m = analyze(samples({ texts: samples().texts.filter((t) => t.element !== 'h1') }));
    expect(m.fonts.display?.size).toBe(32);
    expect(m.fonts.heading).toBeUndefined();
  });

  it("doesn't take a hero's big subtitle as the body font", () => {
    const hero = text({ chars: 5000, area: 5000 * 28 * 28 * 0.5, font: font({ size: 28, weight: 300 }) });
    expect(analyze(samples({ texts: [...samples().texts, hero] })).fonts.body?.size).toBe(16);
    // only big text on screen: that is the body then
    expect(analyze(samples({ texts: [hero] })).fonts.body?.size).toBe(28);
  });

  it('takes a big h2 as display over a small h1 label', () => {
    const texts = samples().texts.map((t) => (t.element === 'h1' ? { ...t, font: font({ size: 14, weight: 600 }) } : t));
    const m = analyze(samples({ texts }));
    expect(m.fonts.display?.size).toBe(32);
    expect(m.fonts.heading?.size).toBe(14);
    expect(m.elements.h1?.size).toBe(14);
  });

  it('weights the label font by area, so a row of tiny menu buttons does not win', () => {
    const tiny = Array.from({ length: 10 }, () => text({ kind: 'button', element: null, chars: 12, area: 12 * 10 * 10 * 0.5, font: font({ size: 10 }) }));
    const m = analyze(samples({ texts: [...samples().texts, ...tiny] }));
    expect(m.fonts.label?.size).toBe(15);
  });

  it('does not take a pale button as the CTA', () => {
    const pale = { bg: '#f2f5f3', text: '#000000', area: 300 * 50, top: 300 };
    // the variable wins over a pale button
    expect(analyze(samples({ buttons: [pale] })).colors.cta).toBe('#2563eb');
    // no variable: the pale button is still the best there is, with less confidence
    const m = analyze(samples({ buttons: [pale], variables: {} }));
    expect(m.colors.cta).toBe('#f2f5f3');
    expect(m.confidence.colors).toBeLessThan(1);
    // a vivid or dark button beats a bigger pale one
    expect(analyze(samples({ buttons: [pale, { bg: '#111111', text: '#ffffff', area: 100 * 40, top: 300 }] })).colors.cta).toBe('#111111');
  });

  it('turns radii and spacing into named scales', () => {
    const m = analyze(samples());
    expect(m.rounded).toEqual({ sm: 4, md: 8, lg: 12, full: FULL_RADIUS });
    expect(m.radii).toEqual({ button: 8, card: 12, input: 4, image: FULL_RADIUS });
    // 32 is used once: left out
    expect(m.spacing).toEqual({ xs: 8, sm: 12, md: 16, lg: 24, xl: 48 });
    expect(m.spacingBase).toBe(8); // 18 of 20 values are multiples of 8
    expect(analyze(samples({ gaps: [4, 12, 12, 20], paddings: [4, 8, 12, 20, 6] })).spacingBase).toBe(4);
    expect(analyze(samples({ gaps: [5, 7, 9], paddings: [10, 13, 15] })).spacingBase).toBeNull();
    expect(analyze(samples({ gaps: [8, 16, 24], paddings: [8, 16, 32, 48] })).spacingBase).toBe(8);
  });

  it('keeps the JSON under the size cap', () => {
    const variables = Object.fromEntries(Array.from({ length: 400 }, (_, i) => [`--a-very-long-variable-name-number-${i}`, '#123456']));
    const m = fit({ ...analyze(samples()), cssVariables: variables });
    expect(new TextEncoder().encode(JSON.stringify(m)).length).toBeLessThanOrEqual(MEASURED_MAX_BYTES);
    expect(Object.keys(m.cssVariables).length).toBeGreaterThan(0);
  });
});

describe('desktop capture message', () => {
  it('carries the measured values', async () => {
    const measured = analyze(samples());
    const messages: CaptureMessage[] = [];
    const capture = { id: 'c1', capturedAt: '2026-12-12T10:00:00.000Z', file: new Blob([new Uint8Array([1, 2, 3])]), measured };
    for await (const m of captureMessages(capture)) messages.push(m as CaptureMessage);
    expect(messages.at(-1)!.measured).toEqual(measured);
    expect(JSON.parse(JSON.stringify(messages.at(-1))).measured.colors.cta).toBe('#2563eb');
  });
});
