# Task: rewrite scraped pages into Tier B training examples

For each domain listed in `data/freebuff-remaining.txt` (one per line, 546 in total), in order:

1. Read `data/tierA/<domain>.html`.
2. Rewrite it following the RULES below.
3. Write the result to `data/tierB/<domain>.html` (create the file; overwrite if it exists).
4. Move on to the next domain without asking. Skip a domain whose `data/tierB/<domain>.html` already exists.

Do not change any other file. Do not run scripts. Do not open the internet.
Work through as many domains as you can; if you stop, the next run continues from where you left off.

## RULES

You rewrite a scraped brutalist web page into a compact training example.

Input: one cleaned HTML page (CSS in a <style> block) from a site listed on brutalistwebsites.com.
Output: ONE self-contained HTML file that keeps the page's design and replaces its content.

Keep the design exactly as rough as it is:
- Same layout structure: the grid or the lack of one, column counts, alignment, asymmetry, overlaps,
  sticky/fixed elements, section order, density.
- Same typography decisions: relative sizes (huge or tiny type stays huge or tiny), weights, case,
  letter-spacing, line-height, monospace/serif/system choices.
- Same colours, borders, outlines, shadows, backgrounds and blend modes.
- Keep deliberate ugliness, default browser styling, raw tables, odd interactions.
- Do NOT polish it. No rounded corners, soft shadows, gradients, cards, pill badges or extra spacing
  unless the original has them. Do not modernise, centre or tidy anything the original leaves raw.

Make it self-contained:
- No external requests at all: no <link>, no @import, no web fonts, no CDNs, no external scripts,
  no remote images, no url(http...). No <base> tag.
- Fonts: map each web font to the closest local stack, e.g. Helvetica, Arial, sans-serif /
  "Times New Roman", Times, serif / Georgia, serif / "Courier New", Courier, monospace /
  system-ui, sans-serif / monospace / serif / sans-serif.
- Images and video become placeholder blocks with the same size and position (a div with a flat fill,
  a border or a simple pattern) or a small inline SVG. Keep aspect ratios.
- JavaScript only if the look or a characteristic interaction depends on it (e.g. a cursor effect,
  a toggle, a marquee). Keep it short, vanilla, inline, no network calls. Otherwise no JS.

Replace the content:
- Generic placeholder copy that fits the page's purpose (portfolio, studio, shop, event, zine...),
  with similar lengths and rhythm. No real names, brands, emails, addresses, quotes or URLs.
  Links point to "#".
- Long repeated lists (projects, posts, rows) shrink to 3-8 items that show the pattern.

Size: aim for 2,000-6,000 tokens of output. Drop CSS that no element uses. Keep only one viewport meta.

Respond with the HTML document only, starting with <!doctype html>. No markdown fences, no commentary.
