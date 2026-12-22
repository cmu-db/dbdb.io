# Custom icons

Monochrome SVG icons used with the same syntax as Font Awesome. The style
class `fa-dbdbio` plays the role of `fa-solid` or `fa-brands`:

```html
<i class="fa-dbdbio fa-databricks"></i>
<i class="fa-dbdbio fa-mistral fa-lg me-1"></i>
```

## Adding an icon

1. Save a single-color SVG as `src/<name>.svg`. The name must be lowercase
   letters, digits and dashes, and must not already be a Font Awesome icon
   name (and not `dbdbio`). `src/databricks.svg` becomes the class
   `fa-databricks`, used as `fa-dbdbio fa-databricks`.
2. Commit it. The pre-commit hook rebuilds the generated files and adds
   them to the same commit. Without the hook, run the build yourself:

   ```bash
   uv run python manage.py build_icons
   ```

The icon field of a database object (e.g. an AttributeOption) can then hold
`fa-dbdbio fa-databricks`. It renders on the site, in the admin, and on OG share cards.

### One-time hook setup (per clone)

```bash
git config core.hooksPath scripts/git-hooks
```

The hook only runs when a commit touches `src/`. It builds from the files in
the working tree, so leave other unfinished SVGs out of `src/` while you commit.
CI runs `build_icons --check` and fails if the generated files are stale.

## What the SVG may contain

Only the `viewBox` and the `<path d="…">` data are kept. Colors, styles,
scripts and editor metadata are dropped, and the icon is painted in the
surrounding text color. `transform` attributes (e.g. Inkscape's layer
`translate()`) are applied, and `<rect>`, `<circle>`, `<ellipse>`,
`<polygon>` and `<polyline>` are converted to paths. The build refuses:

- more than one fill color, e.g. a light background circle behind the logo:
  delete the background or give every shape the same fill;
- partly transparent shapes (`opacity` or `fill-opacity` below 1): delete
  them or make them opaque;
- text, images, `<use>` and `<line>`: in Inkscape use *Path → Object to Path*;
- strokes without fill: *Path → Stroke to Path*;
- shapes that mix the `nonzero` and `evenodd` fill rules: combine them into
  one path (*Path → Combine*).

## Generated files (do not edit)

- `static/core/css/icons.css`: one CSS mask per icon, loaded after Font Awesome.
- `static/core/fonts/custom-icons.json`: the same shapes in Font Awesome's
  `icons.json` format, used by the OG-card renderer.
