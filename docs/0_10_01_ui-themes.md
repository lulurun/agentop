# Writing a theme

A theme restyles the viewer's colours, shape, shadows, type, the terminal palette, the canvas and a few named looks. It is **data**: one JSON file that the viewer validates and turns into styles itself. A theme can never carry CSS, a selector, `url()`, a script, HTML, SVG or a remote address. Anything of that kind is either rejected or ignored, and never reaches the page.

This page is for theme authors. For how the viewer is laid out, see [UI layout](0_10_ui.md). For how a user imports and removes themes, see [Using themes](#using-themes).

Every JSON example here is checked by `ui/src/theme/docs.test.ts` with the same validator the viewer runs on import. A fence tagged `theme-valid` must import. A fence tagged `theme-invalid` must be refused, and the text beside it says why.

## The package

One UTF-8 JSON file, at most **6 MiB**. The viewer checks the file size before it reads the file.

```json theme-valid
{
  "format": "agentop-theme",
  "schema": 1,
  "id": "square",
  "name": "Square corners"
}
```

| Field | Rule |
|---|---|
| `format` | required, exactly `"agentop-theme"` |
| `schema` | required, integer `1` for a standard theme, `2` for a theme that requires effects, `3` for a canvas, `4` for a canvas with workbench glass support, or `5` for floating panels |
| `id` | required, 1 to 64 characters of lowercase letters, digits and `-`, starting with a letter or digit. `default` is reserved |
| `name` | required, 1 to 64 characters, no control characters. It is shown as plain text |
| `shared` | optional, values for both schemes, and the only place for `hooks` |
| `dark`, `light` | optional, values for one scheme only |
| `fonts`, `images` | optional, embedded assets (see [Fonts and the image](#fonts-and-the-image)) |
| `effects` | required for schema 2 and optional for schemas 3 to 5. Schema 1 ignores the field and reports a warning |
| `canvas` | required for schemas 3 to 5. Schemas 1 and 2 ignore the field and report a warning |
| `panels` | required for schema 5 (see [Floating panels](#floating-panels-schema-5)). Schemas 1 to 4 ignore the field and report a warning |

Rules that apply everywhere in the file:

- A **duplicate key** anywhere (including one written with escapes, such as `"name"`) refuses the whole file.
- An **unknown top-level field, token or hook name** is ignored and listed as a warning. It is never copied anywhere.
- A **known token with a wrong type, an out-of-grammar value, or a value out of bounds**, and an **unknown value of a known hook**, refuse the whole file. The message names the token.
- An `id` that is already installed does not duplicate: see [Importing again](#importing-again).

## Inheritance: write only what you change

Effective values are, per scheme, **Default ← `shared` ← `dark` or `light`**. Leave out everything you do not want to change; it keeps the Default value of the running build. A theme with one token is a complete theme.

```json theme-valid
{
  "format": "agentop-theme",
  "schema": 1,
  "id": "soft-corners",
  "name": "Soft corners",
  "shared": { "radius-md": "10px", "radius-lg": "12px", "hooks": { "tab-style": "underline" } },
  "dark": { "term-selection": "#9db2ff4d" },
  "light": { "term-selection": "#2f4ed640" }
}
```

A value in `dark` reaches only the dark scheme and a value in `light` only the light scheme. Which scheme is shown follows the user's Appearance setting (system, light or dark), and changes live.

Some tokens are aliases in Default: an unset `control-line` follows `line`, `focus` follows `action`, `term-cursor` follows `term-fg`. Moving `line` therefore moves them too.

## Tokens

Token names are written without the `--` of the CSS custom property. Colours may be written in upper case and are stored in lower case.

| Grammar | Form | Used by |
|---|---|---|
| opaque colour | `#rrggbb` | all colour, terminal and search tokens |
| colour with alpha | `#rrggbb` or `#rrggbbaa` | `term-selection`, `backdrop`, `scrim`, and the colour of a shadow |
| length | `0px`, or 1 to 2 digits with up to 2 decimals and `px`, such as `6px` or `0.5px` | shape and `font-size-base`, each within its bounds below |
| shadow | `none`, or `<x> <y> <blur> <colour>` with single spaces | x and y from -24px to 24px, blur from 0px to 48px, colour with optional alpha |

| Group | Tokens and bounds |
|---|---|
| Surfaces and text | `ink surface raised line text quiet` |
| Controls | `control-line focus action action-ink` |
| Status | `running starting failed exited` |
| Tool badges | `tool-claude tool-codex tool-antigravity` |
| Code colours | `syn-keyword syn-string syn-number syn-comment syn-title syn-type syn-attr syn-meta` |
| Backdrops | `backdrop scrim` (alpha allowed) |
| Terminal | `term-bg term-fg term-cursor` (opaque), `term-selection` (alpha allowed), and optional `ansi-0` to `ansi-15` |
| Search | `search-match search-match-ruler search-active search-active-ruler` (opaque), `highlight-bg highlight-fg highlight-active-bg highlight-active-fg` |
| Type | `weight-strong` is `500` or `600`; `font-size-base` is 13px to 15px |
| Shape | `radius-sm radius-md radius-lg radius-xl` are 0px to 16px; `radius-pill` is 0px to 24px, or `999px`; `border-width` is 1px to 2px; `edge-width` is 2px to 6px |
| Elevation | `shadow-popover shadow-menu shadow-dialog shadow-card` |

This list is machine-checked: the test below builds a theme from it and imports it.

```text theme-tokens
ink: #101418
surface: #161b22
raised: #1e252e
line: #2b3440
text: #e6edf3
quiet: #a7b4c2
control-line: #7d8b9b
focus: #9db2ff
action: #9db2ff
action-ink: #10141c
running: #4cc2ad
starting: #e4b352
failed: #ec7a68
exited: #8c99a8
tool-claude: #e08a6b
tool-codex: #5fc79b
tool-antigravity: #7aa7ff
syn-keyword: #ff8f80
syn-string: #8bd8a3
syn-number: #e8c27a
syn-comment: #8794a3
syn-title: #9db2ff
syn-type: #7fd1e0
syn-attr: #e0b0ff
syn-meta: #a7b4c2
backdrop: #080b108c
scrim: #080b1080
term-bg: #0d1117
term-fg: #e6edf3
term-cursor: #e6edf3
term-selection: #9db2ff4d
ansi-0: #484f58
ansi-7: #b1bac4
ansi-15: #ffffff
search-match: #775c16
search-match-ruler: #e5bb53
search-active: #ffe08a
search-active-ruler: #ffe08a
highlight-bg: #775c16
highlight-fg: #ffffff
highlight-active-bg: #ffe08a
highlight-active-fg: #111111
weight-strong: 500
font-size-base: 15px
radius-sm: 2px
radius-md: 6px
radius-lg: 8px
radius-xl: 10px
radius-pill: 999px
border-width: 2px
edge-width: 4px
shadow-popover: 0px 8px 24px #00000066
shadow-menu: 0px 6px 16px #00000055
shadow-dialog: none
shadow-card: 0px 1px 3px #00000040
```

### ANSI palette (optional)

`ansi-0` to `ansi-15` set the terminal's 16 standard colours. They are optional: an unset one keeps xterm's standard colour. An overridden one is checked against `term-bg` like any text colour. The standard colours themselves are only reported, not refused, and carry whatever contrast the standard palette has against your `term-bg`.

### Hooks

Hooks pick one of a few built-in looks. They are written only in `shared.hooks`; a `hooks` object inside `dark` or `light` refuses the file. The first value of each is Default and changes nothing.

| Hook | Values | What it changes |
|---|---|---|
| `selection-style` | `edge`, `fill`, `outline` | the current row in session, project and memory lists |
| `tab-style` | `flat`, `underline`, `pill` | the active tab |
| `panel-divider` | `line`, `gap`, `none` | the lines between panels (widths never change) |
| `heading-case` | `none`, `uppercase`, `small-caps` | section and dialog headings |
| `motion` | `subtle`, `none`, `lively` | transitions and loops. `none` removes them, `lively` lengthens transitions. The user's reduced-motion setting always wins |

The layout itself (header and tab bar heights, panel limits, breakpoints, touch minimums, focus-ring presence, status mark shapes, terminal line height and the user's terminal font size) is not themeable.

## Effects (schema 2)

Use schema 2 to add a focus halo to the shared Select buttons, a color accent on selected tabs, or a brief halo on the composer dot while it checks or clears. A schema-1 viewer rejects the entire package with a newer-agentop notice. Distribute a schema-1 edition under a different ID if you support those viewers. Import uses the same local JSON picker as schema 1.

Schema 2 is supported by deployed viewers built from [agentop main](https://github.com/lulurun/agentop/tree/main) at [`7004029`](https://github.com/lulurun/agentop/commit/7004029) or a descendant. To try Aurora, download the [effects JSON](https://raw.githubusercontent.com/lulurun/agentop-theme-aurora/main/aurora-inspired-effects.json) and follow [Using themes](#using-themes). For an older viewer with theme import, use the [schema-1 JSON](https://raw.githubusercontent.com/lulurun/agentop-theme-aurora/main/aurora-inspired.json).

```json theme-valid
{
  "format": "agentop-theme",
  "schema": 2,
  "id": "aurora-inspired-effects",
  "name": "Aurora Inspired Effects",
  "shared": { "hooks": { "tab-style": "underline" } },
  "dark": { "quiet": "#a7b4c2" },
  "effects": {
    "pulse": "gentle",
    "dark": { "glow": "bright", "tabAccent": ["#7aa2ff", "#c084fc"] },
    "light": { "glow": "soft", "tabAccent": ["#4f46e5", "#9333ea"] }
  }
}
```

| Field | Values and paint |
|---|---|
| `effects.pulse` | Optional `"gentle"`. The composer busy dot has a static core with one 4.8-second halo cycle. Its phase text and border stay visible. |
| `effects.dark.glow`, `effects.light.glow` | Optional `"soft"` or `"bright"`. The inset halo uses the effective `focus` color at up to 16% or 24% coverage. The outline and caret stay visible. The viewer checks label and caret contrast across the full coverage range, including hover and expanded states. |
| `effects.dark.tabAccent`, `effects.light.tabAccent` | Optional pair of opaque `#rrggbb` colors, interpolated in sRGB. Equal colors give a solid accent. Set `shared.hooks.tab-style` to `"underline"`. The decorative stripe paints in a lane separate from text and the solid selection indicator. A browser without content-box clipping paints the accent in the tab's existing right border. |

The object must contain at least one effect. Omitting a scheme's effect turns it off in that scheme. Effects accept only the fields and values in the table. Unknown keys, duplicate keys, extra stops and alpha colors in that object cause a refusal. Reduced motion or `motion: "none"` leaves the busy dot static. Forced colors uses system focus and selection and disables the decorative effects.

On reload, the viewer can show cached solid colors while it checks the installed file. Effects appear only after that check succeeds. If you open an older viewer at the same origin with a schema-2 theme selected, it can restore Default and keep the installed file for export. After upgrading again, you can reselect the installed schema-2 edition.

## Fonts and the image

```json theme-shape
{
  "format": "agentop-theme",
  "schema": 1,
  "id": "with-assets",
  "name": "With assets",
  "fonts": { "ui": [{ "weight": 400, "data": "d09GMg==" }] }
}
```

This example only shows the shape. `d09GMg==` is the four bytes `wOF2`, enough to pass the package check, but the viewer loads every face as a real font on import, so a placeholder like this is refused there. Use your own base64 WOFF2.

| Item | Rule |
|---|---|
| Fonts | roles `ui` (weights 400, 500, 600) and `code` (weights 400, 700); at most 5 faces; each face at most 1 MiB decoded; **WOFF2 only**; a role that has any face must include 400; one face per role and weight. Each face must load as a font or the import is refused |
| Image | one slot, `backdrop`: an embedded `data:image/png`, `jpeg` or `webp` base64 URL whose bytes match its type; at most 1 MiB; at most 4096 pixels on a side and 8 megapixels (the size is read from the header before decoding). It is painted only behind dialogs and drawers, never under text or the terminal |
| Total | all decoded assets together at most 4 MiB |

A packaged family is always followed by the built-in font stack, so glyphs your font lacks still render. At 1 MiB per face, most full CJK fonts do not fit and CJK text uses the built-in fallback. WOFF2 decompression is left to the browser.

An image or font that is not embedded (`https:`, `blob:`, a path, SVG) is refused. Nothing is ever fetched.

**Engine support.** Fonts and the image load only through the browser's `FontFace` and `data:` image support, under the viewer's unchanged Content Security Policy. They are **verified on Chromium only**. On Firefox, WebKit (Safari, the Linux desktop app's WebKitGTK) and WebView2 they are unverified: where a face cannot load, import is refused with a notice, and a stored theme whose face fails to load at startup falls back to the built-in fonts with a notice. Colours, shape and hooks do not depend on this.

## Contrast rules

Import checks readability, against the colours as they are finally drawn: after inheritance from Default, and after any transparent colour or tint is composited over what is behind it, in both schemes.

- **Text** pairs need **4.5:1**. There is no large-text allowance.
- **Non-text** pairs that carry meaning need **3:1**: the border of fields and triggers (`control-line`), the focus ring (`focus`), the selection edge, status marks, and the terminal cursor against `term-bg`.
- **Decorative** separators, disabled controls, backdrops and shadows are exempt.
- Pairs your theme **does not change** are left alone. A pair Default itself fails, such as muted text on a divider line or the light-scheme status colours, may be kept but not made worse: its floor is the lower of 4.5 and Default's own ratio. The import message counts these inherited limits. This is no claim that Default meets WCAG.
- Pairs that appear only when you choose a hook (text on the `fill` tint, the `pill` tab, an `outline` ring) get the full 4.5 or 3, with no leniency.

Changing `ink`, `surface`, `raised` or `term-bg` changes the field-border pairs, and Default's `line` is far below 3:1 on every one of them. A theme that changes those surfaces must therefore also set `control-line` to at least 3:1 against them.

```json theme-contrast-invalid
{
  "format": "agentop-theme",
  "schema": 1,
  "id": "dim-fields",
  "name": "Dim fields",
  "dark": { "ink": "#181b22" }
}
```

That file is valid JSON and every value is in grammar, but the import is refused: `control-line` against the new `ink` falls below 3:1 (the message lists the pair and its ratio), and so do two inherited pairs the change made worse. Setting `control-line` in the same scheme fixes it:

```json theme-valid
{
  "format": "agentop-theme",
  "schema": 1,
  "id": "night-ink",
  "name": "Night ink",
  "dark": {
    "ink": "#0f1319",
    "surface": "#161b22",
    "raised": "#1e252e",
    "control-line": "#7d8b9b",
    "term-bg": "#0b0f14"
  }
}
```

Colours also sit on tints of each other: `action` is mixed into the current-row and tab backgrounds, so changing `action` alone, even slightly, can push `quiet` or `text` on those tints under their floor (the message lists the pair). Change `action` together with the text colours it sits under, and read the list the import gives.

The check also refuses overridden `ansi-N` colours that are unreadable on `term-bg`.

## Canvas and glass (schema 3)

Use schema 3 for a canvas gradient with optional glass on the header and docked side panels. Use schema 4 to add [workbench glass](#workbench-glass-schema-4), and schema 5 to add [floating panels](#floating-panels-schema-5) on top of that. A viewer that predates the package schema refuses it with the newer-agentop notice. Schemas 3 to 5 may also set [effects](#effects-schema-2).

| Object or field | Rule |
|---|---|
| `canvas` | Required at the top level. Set `dark`, `light`, or both. |
| `canvas.<scheme>.base` | Required opaque `#rrggbb` colour underneath the blooms. |
| `canvas.<scheme>.blooms` | Optional array of 0–4 layers. The first is closest to the base. |
| `canvas.<scheme>.glass` | Optional object with at least one fill. Schema 3 accepts `header`, `left` and `right`. Schema 4 also accepts `tabs`, `main` and `dialog`. Each fill is `#rrggbb` or `#rrggbbaa` with an alpha byte from `66` to `ff` (40–100%). Optional `blur` is 0–24 px and applies to the header and docked side panels. Omit it or use 0 for an unblurred fill. |

Every bloom requires these fields. Numbers must be JSON integers. Colour hex digits are case-insensitive, and unknown keys anywhere inside `canvas` are refused.

| Field | Radial bloom | Linear bloom |
|---|---|---|
| `kind` | `"radial"` | `"linear"` |
| `color` | Opaque `#rrggbb` | Opaque `#rrggbb` |
| `opacity` | 5–100% at the centre | 5–100% at the start edge |
| `x`, `y` | 0–100% of viewport width and height, for the centre | |
| `width`, `height` | 10–150% of viewport width and height, for the ellipse radii | |
| `angle` | | 0–359 CSS degrees. At 0 the colour starts at the bottom and fades upwards. |
| `fade` | 30–100% of the radius to reach zero opacity | 10–100% of the gradient line to reach zero opacity |

```json theme-valid
{
  "format": "agentop-theme",
  "schema": 3,
  "id": "glass-bloom",
  "name": "Glass bloom",
  "shared": {"hooks": {"panel-divider": "gap"}},
  "dark": {
    "ink": "#0c1220", "surface": "#161b26", "raised": "#1f2531", "line": "#2a3240",
    "text": "#e7eaf0", "quiet": "#a3adbf", "action": "#7fb0ff", "action-ink": "#05070b",
    "control-line": "#7d8594", "running": "#4cc6e8", "starting": "#d39a45", "failed": "#f58a80",
    "exited": "#98a1b2", "tool-claude": "#eb9a7c", "tool-antigravity": "#b3a2ff"
  },
  "light": {
    "ink": "#eef2f8", "surface": "#fbfdff", "raised": "#f1f2f4", "line": "#e3e6eb",
    "text": "#121620", "quiet": "#4f5866", "action": "#1a4cad", "action-ink": "#ffffff",
    "control-line": "#767b84", "running": "#0a6280", "failed": "#a02a22", "exited": "#545d6b",
    "starting": "#875818", "tool-claude": "#8f3f22", "tool-codex": "#136039", "tool-antigravity": "#5a39c9"
  },
  "canvas": {
    "dark": {
      "base": "#07090d",
      "blooms": [
        {"kind": "radial", "color": "#1d4fa8", "opacity": 90, "x": 14, "y": 18, "width": 42, "height": 46, "fade": 70},
        {"kind": "radial", "color": "#4b2c9a", "opacity": 90, "x": 86, "y": 12, "width": 38, "height": 44, "fade": 72},
        {"kind": "radial", "color": "#0e6a6b", "opacity": 90, "x": 62, "y": 92, "width": 48, "height": 52, "fade": 70}
      ],
      "glass": {"header": "#161a22c0", "left": "#12151ccc", "right": "#161a22c0", "blur": 16}
    },
    "light": {
      "base": "#eef2f8",
      "blooms": [
        {"kind": "radial", "color": "#9cc2ff", "opacity": 90, "x": 14, "y": 18, "width": 42, "height": 46, "fade": 70},
        {"kind": "radial", "color": "#c7b5ff", "opacity": 90, "x": 86, "y": 12, "width": 38, "height": 44, "fade": 72},
        {"kind": "linear", "color": "#9be6e0", "opacity": 60, "angle": 0, "fade": 45}
      ],
      "glass": {"header": "#ffffffb8", "left": "#fafbfdd1", "right": "#ffffffb8", "blur": 16}
    }
  }
}
```

The viewer builds the gradient from those colours and integers. A URL in a colour field is refused with `Invalid theme canvas: canvas.dark.blooms.0.color must be an opaque #rrggbb colour.`

```json theme-invalid
{
  "format": "agentop-theme",
  "schema": 3,
  "id": "image-bloom",
  "name": "Image bloom",
  "canvas": {
    "dark": {
      "base": "#07090d",
      "blooms": [{"kind": "radial", "color": "url(https://example.com/a.png)", "opacity": 90, "x": 14, "y": 18, "width": 42, "height": 46, "fade": 70}]
    }
  }
}
```

### Workbench glass (schema 4)

Each fill is independently optional in each scheme.

| Field | Surface |
|---|---|
| `tabs` | The workbench tab strips. Active tab fills continue to mark the selection. |
| `main` | The workbench content, including the session form, Memory lists, Dialogues, Status and file diffs. |
| `dialog` | App dialogs such as Settings and Connect to a service, and the inline Status confirmation. The fill composites over a viewport-aligned copy of the canvas, separate from the modal backdrop and live app content. |

```json theme-valid
{
  "format": "agentop-theme",
  "schema": 4,
  "id": "workbench-bloom",
  "name": "Workbench bloom",
  "dark": {
    "quiet": "#c6cfe0", "action": "#b0d0ff", "running": "#4cc6e8",
    "starting": "#d39a45", "failed": "#fb9188", "control-line": "#8e9cb0"
  },
  "canvas": {
    "dark": {
      "base": "#05070b",
      "blooms": [
        {"kind": "radial", "color": "#1d4fa8", "opacity": 100, "x": 44, "y": 16, "width": 54, "height": 62, "fade": 100}
      ],
      "glass": {"tabs": "#12161f99", "main": "#12161f99", "dialog": "#12161f99"}
    }
  }
}
```

The workbench fills use unblurred gradients to keep backdrop filtering limited to three docked panels. The terminal and source-code preview use their opaque palette backgrounds for ANSI and syntax colours. Inputs, composers and menus use solid tokens, which keeps field text and carets on the checked colours. The built-in theme confirmation and recovery controls keep their fixed opaque palette.

Below 900 px, the side panels can open as drawers over the terminal.

| Condition | Canvas and panels |
|---|---|
| Reduced transparency | Panels and dialogs use their regular opaque fills. |
| Forced colours or viewport below 900 px | The canvas and glass are off. |
| Browser without backdrop-filter support | Workbench and dialog fills are opaque. Header and docked side fills appear unblurred. |
| Browser without CSS `:has()` support | Workbench and dialog fills are opaque. |
| Reload before validation, recovery URL, reset chord or refused file | The viewer paints opaque panels. |
| Scheme without a canvas, or panel without a glass fill | The panel uses its regular opaque fill. |

On reload, cached solid colours can appear while the viewer validates the installed file. If an older viewer restores Default, the installed file remains available for export or for use after upgrading.

### Contrast over glass

Import checks each glass panel against a range of possible backgrounds. It composites every combination of zero and maximum coverage for the blooms, in layer order, under the panel fill. The resulting per-channel minima and maxima bound the panel's luminance at any viewport or panel size. Blur averages colours within those same bounds.

Text, muted labels, links, and tool badges must meet 4.5:1 across the relevant glass surfaces, including tints for errors, Memory highlights and added or removed diff lines. Field borders, focus rings, status marks and tab selection indicators must meet 3:1. Every glass pair gets the full threshold.

This Sunburst file passes the grammar check, but the bright bloom behind its header brings `quiet` down to 1.57:1. Import reports `dark quiet / glass header: 1.57 < 4.50`. Raising the glass alpha, lowering bloom opacity or darkening the bloom can restore contrast.

```json theme-contrast-invalid
{
  "format": "agentop-theme",
  "schema": 3,
  "id": "sunburst",
  "name": "Sunburst",
  "canvas": {
    "dark": {
      "base": "#161b22",
      "blooms": [{"kind": "radial", "color": "#ffd27a", "opacity": 100, "x": 80, "y": 10, "width": 60, "height": 60, "fade": 80}],
      "glass": {"header": "#1c222b80"}
    }
  }
}
```

## Floating panels (schema 5)

Use schema 5 to show the header, the side panels and the middle panel as rounded panels that float over the canvas, with gaps between them. A schema-5 package is a schema-4 package plus a required top-level `panels` object. `canvas` stays required, because the gaps show it. A viewer that predates schema 5 refuses the file with the newer-agentop notice. Keep a schema-4 edition under a different ID for those viewers.

| Field | Rule |
|---|---|
| `panels.margin` | Required integer, 0–24 px. The space between the window edge and the outer panels, on all four sides. |
| `panels.gap` | Required integer, 0–32 px. The space below the header, and between each open side panel and the middle panel. The side splitters sit centred in it. |
| `panels.radius` | Required integer, 0–24 px. The corner radius of the header, the side panels and the middle panel only. The `radius-*` tokens keep their 0–16 px range, so dialogs, menus and controls are unchanged. |
| `panels.<scheme>.rim` | Optional `#rrggbb` or `#rrggbbaa`. A 1 px ring around each panel. |
| `panels.<scheme>.shadow` | Optional `#rrggbbaa` with an alpha byte from `00` to `99` (0–60%). The colour of a fixed drop shadow under each panel. |

`margin`, `gap` and `radius` are shared by both schemes, so switching Appearance never moves a panel or resizes the terminal. `dark` and `light` set at least one of `rim` and `shadow`, and apply even to a scheme without a canvas, whose gaps then show the regular background. Numbers must be JSON integers, and unknown keys anywhere inside `panels` are refused. Saved panel widths keep their meaning: a panel's own width. The margins and gaps come out of the window first. A gap of 0 with a large radius leaves small triangles of canvas between the corners, which is allowed.

```json theme-valid
{
  "format": "agentop-theme",
  "schema": 5,
  "id": "floating-bloom",
  "name": "Floating bloom",
  "dark": {
    "quiet": "#c6cfe0", "action": "#b0d0ff", "running": "#4cc6e8",
    "starting": "#d39a45", "failed": "#fb9188", "control-line": "#8e9cb0"
  },
  "canvas": {
    "dark": {
      "base": "#05070b",
      "blooms": [
        {"kind": "radial", "color": "#1d4fa8", "opacity": 100, "x": 44, "y": 16, "width": 54, "height": 62, "fade": 100}
      ],
      "glass": {"tabs": "#12161f99", "main": "#12161f99", "dialog": "#12161f99"}
    }
  },
  "panels": {
    "margin": 12,
    "gap": 12,
    "radius": 20,
    "dark": {"rim": "#ffffff1f", "shadow": "#00000073"},
    "light": {"rim": "#0f172a14", "shadow": "#0f172a1a"}
  }
}
```

The shadow is a colour, never CSS. This file is refused with `Invalid theme panels: panels.dark.shadow must be #rrggbbaa with alpha 00 to 99.`

```json theme-invalid
{
  "format": "agentop-theme",
  "schema": 5,
  "id": "sneaky-shadow",
  "name": "Sneaky shadow",
  "canvas": {"dark": {"base": "#05070b"}},
  "panels": {
    "margin": 12, "gap": 12, "radius": 22,
    "dark": {"shadow": "0 0 40px red;}body{display:none"}
  }
}
```

A radius of `"22px"` or `28` is refused with `Invalid theme panels: panels.radius must be an integer from 0 to 24.`

| Condition | Floating panels |
|---|---|
| Viewport below 900 px | Off: the standard layout, with the side panels as drawers over the terminal. |
| Forced colours | Off: the standard bordered layout, which stays readable without shadows or backgrounds. |
| Reduced transparency | The geometry stays. Panels use their regular opaque fills over the opaque canvas. |
| Reduced motion | Unchanged: panels never animate. |
| Browser without backdrop-filter or CSS `:has()` support | The panels still float, with the fills described for [workbench glass](#workbench-glass-schema-4). |
| Reload before validation, recovery URL, reset chord or refused file | The standard square layout, until the installed file is validated. |

### Contrast in the gaps

The splitter highlight and the focus line are drawn in the gaps, over the bare canvas. When `margin` or `gap` is above 0, import checks `action` against the canvas range of every scheme with a canvas, computed as for [glass](#contrast-over-glass), and requires 3:1. Rims and shadows are decorative and are not checked. If a panel's fill and the canvas are close in luminance, set a rim: around 8% alpha of a dark colour in light themes, 10–14% of a light colour plus the shadow in dark themes.

This file passes the grammar check, but the canvas behind the gaps runs from near black to near white, which spans the luminance of `action`, so the worst case is 1:1. Import reports `dark action / canvas gap: 1.00 < 3.00`.

```json theme-contrast-invalid
{
  "format": "agentop-theme",
  "schema": 5,
  "id": "bright-gaps",
  "name": "Bright gaps",
  "canvas": {
    "dark": {
      "base": "#05070b",
      "blooms": [{"kind": "radial", "color": "#f0f4ff", "opacity": 100, "x": 50, "y": 50, "width": 80, "height": 80, "fade": 100}]
    }
  },
  "panels": {"margin": 12, "gap": 12, "radius": 20}
}
```

## What is refused

```json theme-invalid
{
  "format": "agentop-theme",
  "schema": 1,
  "id": "sneaky",
  "name": "Sneaky",
  "shared": { "text": "#ffffff;}body{display:none" }
}
```

A token takes only its grammar. The value above is not a colour, so the file is refused; the same goes for `url(...)`, `calc(...)`, `var(...)`, named colours, shorthand `#fff`, numbers where a string is expected, and unitless lengths. More refusals, each of which is tested:

```json theme-invalid
{
  "format": "agentop-theme",
  "schema": 1,
  "id": "default",
  "name": "Reserved"
}
```

`default` is reserved. IDs with capitals, slashes, dots, a trailing newline or more than 64 characters are refused too.

```json theme-invalid
{
  "format": "agentop-theme",
  "schema": 1,
  "id": "hooks-per-scheme",
  "name": "Hooks per scheme",
  "dark": { "hooks": { "motion": "none" } }
}
```

Hooks are shared by both schemes, so they are refused inside `dark` or `light`.

```json theme-invalid
{
  "format": "agentop-theme",
  "schema": 6,
  "id": "from-the-future",
  "name": "From the future"
}
```

A viewer accepts the schema versions it implements. Schema `6` is refused as made for a newer agentop.

```json theme-invalid
{
  "format": "agentop-theme",
  "schema": 1,
  "id": "web-image",
  "name": "Web image",
  "images": { "backdrop": "https://example.com/background.png" }
}
```

Remote addresses are never loaded. Also refused: scripts, HTML or SVG anywhere, raw CSS or selectors, a file over 6 MiB, an image over 4096 pixels on a side, and fonts that are not WOFF2.

Unknown names are not refused, only ignored. This file imports, and the import lists `shared.sparkle`, `shared.hooks.glow` and `extra` as ignored:

```json theme-valid
{
  "format": "agentop-theme",
  "schema": 1,
  "id": "future-proof",
  "name": "Future proof",
  "extra": true,
  "shared": { "radius-sm": "3px", "sparkle": "#ff00ff", "hooks": { "glow": "on" } }
}
```

## Using themes

Download and save the raw JSON file. Open **Settings → Import theme…**, choose the saved file, then press **Confirm** within 15 seconds. Use **Appearance** to choose Light, Dark, or Same as this device. Use **Theme** to switch between Default and installed themes.

| Action | What happens |
|---|---|
| **Import theme…** | choose one JSON file. A refused file names the reason and stores nothing. A new `id` is applied as a preview |
| **Preview, then keep** | a theme is only a preview until the user presses **Confirm** in the "Keep this theme?" dialog. Doing nothing for 15 seconds, pressing Esc or **Revert** restores Default. The dialog uses its own fixed colours and a system font, so a broken theme cannot hide it |
| **Choose Default** | a revert. It is always available |
| <a id="importing-again"></a>**Importing again** | the same `id` with identical bytes does nothing. Different bytes ask **Apply and review** or **Cancel**; Cancel writes nothing, and the installed revision stays until the new one is confirmed |
| **Export** | downloads the stored file, byte for byte, as `<id>.json` |
| **Remove** | a separate action with its own confirmation. Removing the theme in use restores Default first. Default cannot be removed or overwritten |

Switching theme or scheme is live. Nothing reloads and the terminals keep their connection and scrollback; a terminal is resized at most once, and only if the font or size changed.

**Scope.** Themes are stored in the browser, per origin: the same scheme, host and port. Another address, another browser, or the desktop app on a different service port starts with none, and a theme is imported again there. Switching between connections inside one origin keeps the theme. Nothing is uploaded to a service and there is no registry or URL import.

**Storage.** Themes need IndexedDB and writable site data. Without them, or on a full disk, import and selection are refused with a notice and Default stays.

**While one is waiting for confirmation**, import, removal and choosing another theme are refused in every tab of the browser.

### Recovering from an unreadable theme

- Open the viewer with **`?theme=default`** in the address (before any `#`). That page ignores the stored theme. The stored choice is kept, and only an explicit new selection in that page applies a theme.
- **Ctrl+Alt+Shift+R**, or **Ctrl+Alt+Shift+0**, restores Default at any time, keeps the installed themes, and works before the app has loaded. A desktop environment may reserve either chord (GNOME uses Ctrl+Alt+Shift+R for screen recording); neither is verified on native platforms or on layouts with AltGr.
- The Theme picker always uses the system font, so a theme whose glyphs are blank still leaves a readable way back.

Confirmation proves readability only in the scheme and device state at that moment. A confirmed theme that is unreadable in the other scheme, on a touch-only client with no keyboard or address bar, can only be reached through Settings. No universal recovery is claimed. Cached theme colours may paint before fonts and the image have loaded.

If an app update changes Default so that an installed theme no longer passes the contrast check, it is not applied: Default shows, with a notice, and the theme stays installed.

## Known limits

- Everything above was run on **Chromium on Linux** only. Firefox, WebKit, WebKitGTK, WebView2, real touch devices, the installed PWA, the desktop app and screen readers are unverified.
- Default has a few contrast pairs of its own below the thresholds (for example muted text on a divider line, light-scheme status colours, the dark active search match, the viewer's line numbers). They are grandfathered for inheritance, not endorsed.
- Reduced transparency depends on browser support for `prefers-reduced-transparency`. Engines that do not expose it keep the contrast-checked glass fill.
