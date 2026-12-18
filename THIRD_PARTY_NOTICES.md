# Third-party notices

Orchestra itself is licensed under the Apache License 2.0 (see `LICENSE`). The distributed package
also contains the third-party code listed below. Python dependencies are installed separately by
pip/uv from their own distributions and are not part of this package.

## 1. Console static libraries (`src/orchestra/console/static/vendor/`)

Unmodified copies of released npm packages, pinned to exact versions. `VERSIONS.md` in that folder
lists every file with its source URL and SHA-256. Each library's own license text ships next to it.

| Library | Version | License | License text in the package |
|---|---|---|---|
| markdown-it | 14.1.0 | MIT | `vendor/markdown-it.LICENSE` |
| markdown-it-texmath | 1.0.0 | MIT | `vendor/markdown-it-texmath.LICENSE` |
| highlight.js (`@highlightjs/cdn-assets`) | 11.11.1 | BSD-3-Clause | `vendor/highlight/LICENSE` |
| KaTeX (scripts and stylesheet) | 0.16.21 | MIT | `vendor/katex/LICENSE` |
| KaTeX fonts (`vendor/katex/fonts/`, 20 files) | 0.16.21 | OFL-1.1 | `licenses/KaTeX-fonts-OFL-1.1.txt` |
| DOMPurify | 3.2.4 | Apache-2.0 OR MPL-2.0 (used under Apache-2.0) | `vendor/dompurify.LICENSE` |

The KaTeX font files come unmodified from the same npm package but carry their own license: each
font states "Copyright (c) 2009-2010, Design Science, Inc. (<www.mathjax.org>) / Copyright (c)
2014-2018 Khan Academy (<www.khanacademy.org>)" and the SIL Open Font License, Version 1.1, with
the font's own Reserved Font Name. The full license text is in `licenses/KaTeX-fonts-OFL-1.1.txt`,
which also ships in the wheel's license files. Source: <https://github.com/KaTeX/KaTeX/tree/v0.16.21/fonts>.

## 2. Console V2 build output (`src/orchestra/console/static/v2/`)

The Console V2 front end is built from `frontend/console` with Vite. The npm runtime dependency
declared in `frontend/console/package.json` is `vue`, and the build bundles these Vue packages (all
version 3.5.47 at the time of writing, MIT license, Copyright (c) 2018-present, Yuxi (Evan) You):

- `vue`
- `@vue/runtime-dom`
- `@vue/runtime-core`
- `@vue/reactivity`
- `@vue/shared`

The bundle also contains the small module-preload helper that Vite injects (MIT license,
Copyright (c) 2019-present, VoidZero Inc. and Vite contributors). Development-only tools (Vite,
Vitest, TypeScript, vue-tsc, jsdom and their dependencies) are not part of the distributed bundle.

The MIT License (MIT) for the Vue packages:

```
Copyright (c) 2018-present, Yuxi (Evan) You

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in
all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
THE SOFTWARE.
```
